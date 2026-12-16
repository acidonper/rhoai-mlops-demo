import kfp
import kfp.dsl as dsl
from kfp.dsl import (
    component,
    Input,
    Output,
    Dataset,
    Metrics,
    Model,
    Artifact,
)

@component(base_image="tensorflow/tensorflow:2.21.0", packages_to_install=["numpy<2", "pandas==2.2.3", "scikit-learn==1.6.1", "mlflow[kubernetes]==3.18.0"])
def train_model(
    train_data: Input[Dataset],
    val_data: Input[Dataset],
    scaler: Input[Artifact],
    hyperparameters: dict,
    mlflow_tracking_uri: str,
    mlflow_experiment_id: str,
    mlflow_run_id: str,
    trained_model: Output[Artifact],
    training_dependencies: Output[Artifact],
):
    """
    Trains a dense tensorflow model.
    """

    def save_pip_freeze(filename="frozen_requirements.txt"):
        import subprocess
        with open(filename, "w") as f:
            subprocess.run(["pip", "freeze"], stdout=f, text=True)

    training_dependencies.path+=".txt"
    save_pip_freeze(training_dependencies.path)
    
    from keras.models import Sequential
    from keras.layers import Dense, Dropout, BatchNormalization, Activation, Concatenate
    from keras.layers import Input as KerasInput
    from tensorflow.keras.models import Model as KerasModel
    import pickle
    import pandas as pd
    import sklearn
    import tensorflow as tf

    SEED = 42
    tf.random.set_seed(SEED)
    tf.keras.utils.set_random_seed(SEED)
    tf.config.experimental.enable_op_determinism()

    # Autolog writes parameters, epoch metrics, and the Keras model during fit.
    import mlflow
    from os import environ

    tracking_uri = (mlflow_tracking_uri or "").strip() or environ.get("MLFLOW_TRACKING_URI", "").strip()
    if not tracking_uri:
        raise Exception("MLFLOW_TRACKING_URI is not set")
    # Set only in this process. The Kubeflow launcher must not see these,
    # or it tries to close a nested run this task did not create.
    environ["MLFLOW_TRACKING_URI"] = tracking_uri
    environ["MLFLOW_TRACKING_AUTH"] = "kubernetes-namespaced"
    environ["MLFLOW_K8S_INTEGRATION"] = "true"
    environ["MLFLOW_TRACKING_INSECURE_TLS"] = "false"
    # Pipeline arguments win. An empty argument keeps the ID the KFP MLflow
    # plugin injected into this pod.
    experiment_id = (mlflow_experiment_id or "").strip() or environ.get("MLFLOW_EXPERIMENT_ID", "").strip()
    run_id = (mlflow_run_id or "").strip() or environ.get("MLFLOW_RUN_ID", "").strip()
    if experiment_id:
        environ["MLFLOW_EXPERIMENT_ID"] = experiment_id
    if run_id:
        environ["MLFLOW_RUN_ID"] = run_id
    print(f"MLflow experiment_id={experiment_id or '(unset)'} run_id={run_id or '(unset)'}")

    # Autolog stores the Keras model in s3://mlflow-artifacts. The pod's AWS
    # keys are for the pipelines bucket, and boto3 would send them to public AWS.
    def _configure_mlflow_artifact_store():
        import base64
        from kubernetes import client, config
        from kubernetes.client.exceptions import ApiException

        config.load_incluster_config()
        try:
            secret = client.CoreV1Api().read_namespaced_secret(
                "mlflow-artifacts", "redhat-ods-applications"
            )
        except ApiException as exc:
            raise Exception(
                "Cannot read Secret mlflow-artifacts in redhat-ods-applications "
                f"({exc.status}). The pipeline service account needs get on that "
                "Secret so MLflow can write the artifact bucket."
            ) from exc

        def _value(key):
            raw = secret.data[key]
            if isinstance(raw, str):
                raw = raw.encode()
            return base64.b64decode(raw).decode()

        environ["AWS_ACCESS_KEY_ID"] = _value("AWS_ACCESS_KEY_ID")
        environ["AWS_SECRET_ACCESS_KEY"] = _value("AWS_SECRET_ACCESS_KEY")
        endpoint = (environ.get("AWS_S3_ENDPOINT") or "").strip() or "https://s3.openshift-storage.svc:443"
        environ["MLFLOW_S3_ENDPOINT_URL"] = endpoint
        environ["MLFLOW_BOTO_CLIENT_ADDRESSING_STYLE"] = "path"

    _configure_mlflow_artifact_store()
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_workspace("project01")
    if experiment_id:
        mlflow.set_experiment(experiment_id=experiment_id)
    mlflow.autolog()
    
    with open(train_data.path, 'rb') as pickle_file:
        X_train, y_train = pd.read_pickle(pickle_file)
    with open(val_data.path, 'rb') as pickle_file:
        X_val, y_val = pd.read_pickle(pickle_file)
    with open(scaler.path, 'rb') as pickle_file:
        scaler_ = pd.read_pickle(pickle_file)

    inputs = [KerasInput(shape=(1,), name=name) for name in X_train.columns]
    concatenated_inputs = Concatenate(name="input")(inputs)
    x = Dense(32, activation='relu', name="dense_0")(concatenated_inputs)
    x = Dense(64, name="dense_1")(x)
    x = Activation('relu')(x)
    x = Dense(128, name="dense_2")(x)
    x = Activation('relu')(x)
    x = Dense(256, name="dense_3")(x)
    x = Activation('relu')(x)
    output = Dense(y_train.shape[1], activation='sigmoid', name="dense_4")(x)
    model = KerasModel(inputs=inputs, outputs=output)
    model.compile(optimizer='adam', loss='categorical_crossentropy', metrics=['accuracy', 'Precision', 'Recall'])
    model.summary()

    feature_names = list(X_train.columns)
    train_features = [X_train[[name]].to_numpy() for name in feature_names]
    val_features = [X_val[[name]].to_numpy() for name in feature_names]

    train_feature_dataset = tf.data.Dataset.zip(tuple(
        tf.data.Dataset.from_tensor_slices(f) for f in train_features
    ))
    val_feature_dataset = tf.data.Dataset.zip(tuple(
        tf.data.Dataset.from_tensor_slices(f) for f in val_features
    ))

    train_dataset = tf.data.Dataset.zip((train_feature_dataset, tf.data.Dataset.from_tensor_slices(y_train)))
    val_dataset = tf.data.Dataset.zip((val_feature_dataset, tf.data.Dataset.from_tensor_slices(y_val)))

    train_dataset = train_dataset.shuffle(buffer_size=len(y_train), seed=42, reshuffle_each_iteration=False)
    train_dataset = train_dataset.batch(32)
    val_dataset = val_dataset.batch(32)

    epochs = hyperparameters["epochs"]
    # Resume the chosen run so autolog writes to it. With no run id, autolog
    # opens a run in the selected experiment.
    if run_id:
        with mlflow.start_run(run_id=run_id):
            history = model.fit(
                train_dataset,
                validation_data=val_dataset,
                epochs=epochs,
                verbose=True
            )
    else:
        history = model.fit(
            train_dataset,
            validation_data=val_dataset,
            epochs=epochs,
            verbose=True
        )

    print("Training of model is complete")
    
    trained_model.path += ".keras"
    model.save(trained_model.path)
    
    
@component(base_image="tensorflow/tensorflow:2.21.0", packages_to_install=["numpy<2", "tf2onnx==1.17.0", "onnx==1.20.1", "pandas==2.2.3", "scikit-learn==1.6.1", "protobuf==7.34.0"])
def convert_keras_to_onnx(
    keras_model: Input[Artifact],
    onnx_model: Output[Artifact],
):
    import tf2onnx, onnx
    import keras
    import tensorflow as tf
    
    trained_keras_model = keras.saving.load_model(keras_model.path)
    input_signature = [tf.TensorSpec(input_.shape, input_.dtype, input_.name) for input_ in trained_keras_model.inputs]
    trained_keras_model.output_names = ['output']
    onnx_model_proto, _ = tf2onnx.convert.from_keras(trained_keras_model, input_signature)
    
    onnx_model.path += ".onnx"
    onnx.save(onnx_model_proto, onnx_model.path)