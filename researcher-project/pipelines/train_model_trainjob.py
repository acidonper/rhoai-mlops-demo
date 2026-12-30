from kfp.dsl import (
    component,
    Input,
    Output,
    Dataset,
    Artifact,
)


@component(
    base_image="python:3.12",
    packages_to_install=[
        "pip==25.3",
        "setuptools==80.9.0",
        "boto3==1.40.76",
        "mlflow[kubernetes]==3.18.0",
        # Reads the train/val pickles written by preprocess_data (pandas 2.2.3).
        "pandas==2.2.3",
    ],
)
def train_model_trainjob(
    train_data: Input[Dataset],
    val_data: Input[Dataset],
    hyperparameters: dict,
    model_name: str,
    mlflow_tracking_uri: str,
    mlflow_experiment_id: str,
    mlflow_run_id: str,
    kueue_queue_name: str,
    trainer_runtime: str,
    trainer_image: str,
    cpu_request: str,
    cpu_limit: str,
    memory_request: str,
    memory_limit: str,
    timeout_seconds: int,
    trained_model: Output[Artifact],
    training_dependencies: Output[Artifact],
):
    """
    Trains the same dense Keras model as train_model, but inside a Kubeflow
    Trainer v2 TrainJob that Kueue admits through kueue_queue_name.

    This step is only the launcher: it stages the training data in the
    pipelines bucket, creates the TrainJob, waits for it, downloads the
    trained model, and logs the run to MLflow. Outputs match train_model, so
    the convert, evaluate, validate, and register steps are unchanged.
    """
    import json
    import sys
    import time
    import uuid
    from os import environ

    import boto3
    import urllib3
    from kubernetes import client, config
    from kubernetes.client.exceptions import ApiException

    # Keep this step's messages in order with tracebacks in the pod log.
    sys.stdout.reconfigure(line_buffering=True)
    # S3 calls use verify=False against the in-cluster NooBaa endpoint; one
    # InsecureRequestWarning per request floods the log.
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
        namespace = f.read().strip()

    # Pipelines connection (unsuffixed names). Captured now because the MLflow
    # setup below replaces AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY.
    s3_endpoint = environ.get("AWS_S3_ENDPOINT")
    s3_access_key = environ.get("AWS_ACCESS_KEY_ID")
    s3_secret_key = environ.get("AWS_SECRET_ACCESS_KEY")
    s3_bucket = environ.get("AWS_S3_BUCKET")
    s3_region = environ.get("AWS_DEFAULT_REGION") or "us-east-1"
    if not all([s3_endpoint, s3_access_key, s3_secret_key, s3_bucket]):
        raise Exception("aws-connection-pipelines is not mounted on this task")

    s3 = boto3.client(
        "s3",
        endpoint_url=s3_endpoint,
        aws_access_key_id=s3_access_key,
        aws_secret_access_key=s3_secret_key,
        region_name=s3_region,
        verify=False,
    )

    job_name = f"kfp-train-{uuid.uuid4().hex[:8]}"
    prefix = f"trainjobs/{job_name}"
    epochs = int(hyperparameters["epochs"])

    # 1. Stage the preprocessed data where the TrainJob pod can read it.
    s3.upload_file(train_data.path, s3_bucket, f"{prefix}/input/train.pkl")
    s3.upload_file(val_data.path, s3_bucket, f"{prefix}/input/val.pkl")
    print(f"Staged training data in s3://{s3_bucket}/{prefix}/input")

    # 2. Training code run by the TrainJob. Same model, seeds, and batching
    #    as train_model. Passed through the TRAIN_SCRIPT environment variable.
    train_script = r'''
import json
import os
import subprocess

import boto3
import pandas as pd
import tensorflow as tf
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from keras.layers import Dense, Activation, Concatenate
from keras.layers import Input as KerasInput
from tensorflow.keras.models import Model as KerasModel

SEED = 42
tf.random.set_seed(SEED)
tf.keras.utils.set_random_seed(SEED)
tf.config.experimental.enable_op_determinism()

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["AWS_S3_ENDPOINT"],
    aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
    region_name=os.environ.get("AWS_DEFAULT_REGION") or "us-east-1",
    verify=False,
)
bucket = os.environ["AWS_S3_BUCKET"]
prefix = os.environ["TRAINJOB_S3_PREFIX"]

s3.download_file(bucket, f"{prefix}/input/train.pkl", "/tmp/train.pkl")
s3.download_file(bucket, f"{prefix}/input/val.pkl", "/tmp/val.pkl")
X_train, y_train = pd.read_pickle("/tmp/train.pkl")
X_val, y_val = pd.read_pickle("/tmp/val.pkl")

inputs = [KerasInput(shape=(1,), name=name) for name in X_train.columns]
concatenated_inputs = Concatenate(name="input")(inputs)
x = Dense(32, activation="relu", name="dense_0")(concatenated_inputs)
x = Dense(64, name="dense_1")(x)
x = Activation("relu")(x)
x = Dense(128, name="dense_2")(x)
x = Activation("relu")(x)
x = Dense(256, name="dense_3")(x)
x = Activation("relu")(x)
output = Dense(y_train.shape[1], activation="sigmoid", name="dense_4")(x)
model = KerasModel(inputs=inputs, outputs=output)
model.compile(optimizer="adam", loss="categorical_crossentropy", metrics=["accuracy", "Precision", "Recall"])
model.summary()

feature_names = list(X_train.columns)
train_features = [X_train[[name]].to_numpy() for name in feature_names]
val_features = [X_val[[name]].to_numpy() for name in feature_names]
train_feature_dataset = tf.data.Dataset.zip(tuple(tf.data.Dataset.from_tensor_slices(f) for f in train_features))
val_feature_dataset = tf.data.Dataset.zip(tuple(tf.data.Dataset.from_tensor_slices(f) for f in val_features))
train_dataset = tf.data.Dataset.zip((train_feature_dataset, tf.data.Dataset.from_tensor_slices(y_train)))
val_dataset = tf.data.Dataset.zip((val_feature_dataset, tf.data.Dataset.from_tensor_slices(y_val)))
train_dataset = train_dataset.shuffle(buffer_size=len(y_train), seed=42, reshuffle_each_iteration=False).batch(32)
val_dataset = val_dataset.batch(32)

history = model.fit(train_dataset, validation_data=val_dataset, epochs=int(os.environ["EPOCHS"]), verbose=2)
print("Training of model is complete")

model.save("/tmp/model.keras")
with open("/tmp/history.json", "w") as f:
    json.dump({k: [float(v) for v in values] for k, values in history.history.items()}, f)
with open("/tmp/frozen_requirements.txt", "w") as f:
    subprocess.run(["python3", "-m", "pip", "freeze"], stdout=f, text=True)
    subprocess.run(["python3", "-m", "pip", "freeze", "--path", "/tmp/pydeps"], stdout=f, text=True)

for name in ("model.keras", "history.json", "frozen_requirements.txt"):
    s3.upload_file(f"/tmp/{name}", bucket, f"{prefix}/output/{name}")
print(f"Uploaded outputs to s3://{bucket}/{prefix}/output")
'''

    bootstrap = (
        "set -eu\n"
        "export HOME=/tmp\n"
        "python3 -m pip install --quiet --no-cache-dir --target /tmp/pydeps "
        "'numpy<2' 'pandas==2.2.3' 'boto3==1.40.76'\n"
        "export PYTHONPATH=/tmp/pydeps\n"
        'python3 -c "$TRAIN_SCRIPT"\n'
    )

    def _secret_env(name, key):
        return {
            "name": name,
            "valueFrom": {"secretKeyRef": {"name": "aws-connection-pipelines", "key": key}},
        }

    # 3. TrainJob. Kueue suspends it until project LocalQueue admits it.
    #    numNodes is 1: the Keras code is not written for multi-node training.
    labels = {"app.kubernetes.io/part-of": "kfp-training-pipeline"}
    if kueue_queue_name.strip():
        labels["kueue.x-k8s.io/queue-name"] = kueue_queue_name.strip()

    trainjob = {
        "apiVersion": "trainer.kubeflow.org/v1alpha1",
        "kind": "TrainJob",
        "metadata": {"name": job_name, "namespace": namespace, "labels": labels},
        "spec": {
            "runtimeRef": {"name": trainer_runtime},
            "trainer": {
                "image": trainer_image,
                "command": ["/bin/bash", "-c"],
                "args": [bootstrap],
                "numNodes": 1,
                "resourcesPerNode": {
                    "requests": {"cpu": cpu_request, "memory": memory_request},
                    "limits": {"cpu": cpu_limit, "memory": memory_limit},
                },
                "env": [
                    _secret_env("AWS_S3_ENDPOINT", "AWS_S3_ENDPOINT"),
                    _secret_env("AWS_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"),
                    _secret_env("AWS_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"),
                    _secret_env("AWS_S3_BUCKET", "AWS_S3_BUCKET"),
                    _secret_env("AWS_DEFAULT_REGION", "AWS_DEFAULT_REGION"),
                    # NooBaa rejects the default checksum mode of recent boto3.
                    {"name": "AWS_REQUEST_CHECKSUM_CALCULATION", "value": "when_required"},
                    {"name": "AWS_RESPONSE_CHECKSUM_VALIDATION", "value": "when_required"},
                    {"name": "TRAINJOB_S3_PREFIX", "value": prefix},
                    {"name": "EPOCHS", "value": str(epochs)},
                    {"name": "PYTHONUNBUFFERED", "value": "1"},
                    {"name": "TRAIN_SCRIPT", "value": train_script},
                ],
            },
        },
    }

    config.load_incluster_config()
    custom_api = client.CustomObjectsApi()
    core_api = client.CoreV1Api()
    group, version, plural = "trainer.kubeflow.org", "v1alpha1", "trainjobs"

    try:
        custom_api.create_namespaced_custom_object(group, version, namespace, plural, trainjob)
    except ApiException as exc:
        raise Exception(
            f"Cannot create TrainJob {job_name} ({exc.status}): {exc.reason}. "
            "Check that Kubeflow Trainer v2 is installed, that ClusterTrainingRuntime "
            f"'{trainer_runtime}' exists, and that pipeline-runner-dspa can create trainjobs."
        ) from exc
    print(f"Created TrainJob {namespace}/{job_name} (runtime={trainer_runtime}, "
          f"queue={kueue_queue_name or '(none)'}, epochs={epochs})")

    def _print_trainjob_logs():
        # JobSet labels the pods it creates with the TrainJob (JobSet) name.
        try:
            pods = core_api.list_namespaced_pod(
                namespace, label_selector=f"jobset.sigs.k8s.io/jobset-name={job_name}"
            ).items
        except ApiException as exc:
            print(f"Cannot list TrainJob pods ({exc.status})")
            return
        for pod in pods:
            print(f"----- logs of {pod.metadata.name} -----")
            try:
                print(core_api.read_namespaced_pod_log(pod.metadata.name, namespace, container="node"))
            except ApiException as exc:
                print(f"Cannot read logs ({exc.status}): {exc.reason}")

    # 4. Wait for Complete or Failed. Print each condition change, including
    #    Suspended while the job waits for Kueue admission.
    deadline = time.time() + int(timeout_seconds)
    last_seen = None
    succeeded = False
    while time.time() < deadline:
        obj = custom_api.get_namespaced_custom_object(group, version, namespace, plural, job_name)
        conditions = {c["type"]: c for c in obj.get("status", {}).get("conditions", [])}
        summary = sorted((t, c.get("status"), c.get("reason", "")) for t, c in conditions.items())
        if summary != last_seen:
            print(f"TrainJob conditions: {summary}")
            last_seen = summary
        if conditions.get("Complete", {}).get("status") == "True":
            succeeded = True
            break
        if conditions.get("Failed", {}).get("status") == "True":
            _print_trainjob_logs()
            raise Exception(f"TrainJob {job_name} failed: {conditions['Failed'].get('message', '')}")
        time.sleep(10)
    if not succeeded:
        _print_trainjob_logs()
        raise Exception(f"TrainJob {job_name} did not finish within {timeout_seconds} seconds")

    _print_trainjob_logs()
    print(f"TrainJob {job_name} completed")

    # 5. Collect the outputs as this component's artifacts.
    trained_model.path += ".keras"
    training_dependencies.path += ".txt"
    s3.download_file(s3_bucket, f"{prefix}/output/model.keras", trained_model.path)
    s3.download_file(s3_bucket, f"{prefix}/output/frozen_requirements.txt", training_dependencies.path)
    s3.download_file(s3_bucket, f"{prefix}/output/history.json", "/tmp/history.json")
    with open("/tmp/history.json") as f:
        history = json.load(f)
    trained_model.metadata["trainjob"] = job_name

    # 6. MLflow. The TrainJob pod has no MLflow access, so this step logs what
    #    Keras autolog logs in train_model: a LoggedModel named "model", the
    #    training and validation data as "train" / "eval" inputs linked to it,
    #    and the per-epoch metrics (step = epoch) linked to the model and to
    #    their dataset.
    import mlflow
    import numpy as np
    import pandas as pd
    from mlflow import MlflowClient
    from mlflow.data.code_dataset_source import CodeDatasetSource
    from mlflow.entities import LoggedModelInput
    from mlflow.tracking.context import registry as context_registry

    tracking_uri = (mlflow_tracking_uri or "").strip() or environ.get("MLFLOW_TRACKING_URI", "").strip()
    if not tracking_uri:
        raise Exception("MLFLOW_TRACKING_URI is not set")
    # Set only in this process. The Kubeflow launcher must not see these,
    # or it tries to close a nested run this task did not create.
    environ["MLFLOW_TRACKING_URI"] = tracking_uri
    environ["MLFLOW_TRACKING_AUTH"] = "kubernetes-namespaced"
    environ["MLFLOW_K8S_INTEGRATION"] = "true"
    environ["MLFLOW_TRACKING_INSECURE_TLS"] = "false"
    experiment_id = (mlflow_experiment_id or "").strip() or environ.get("MLFLOW_EXPERIMENT_ID", "").strip()
    run_id = (mlflow_run_id or "").strip() or environ.get("MLFLOW_RUN_ID", "").strip()
    print(f"MLflow experiment_id={experiment_id or '(unset)'} run_id={run_id or '(unset)'}")

    # Artifacts go to s3://mlflow-artifacts with its own keys, not the
    # pipelines bucket keys (boto3 would send those to public AWS).
    import base64
    try:
        secret = core_api.read_namespaced_secret("mlflow-artifacts", "redhat-ods-applications")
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
    environ["MLFLOW_S3_ENDPOINT_URL"] = s3_endpoint or "https://s3.openshift-storage.svc:443"
    environ["MLFLOW_BOTO_CLIENT_ADDRESSING_STYLE"] = "path"

    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_workspace(namespace)
    # Same choice as push_to_model_registry: with no experiment ID, use (or
    # create) the experiment named after the model. MLflow's default
    # experiment 0 does not exist on the OpenShift AI server.
    if experiment_id:
        mlflow.set_experiment(experiment_id=experiment_id)
    else:
        mlflow.set_experiment(experiment_name=model_name)
        print(f"MLflow experiment: {model_name}")

    with mlflow.start_run(run_id=run_id or None):
        mlflow.log_params({
            "epochs": epochs,
            "batch_size": 32,
            "optimizer": "adam",
            "loss": "categorical_crossentropy",
            "training_backend": "trainjob",
            "trainjob_name": job_name,
            "trainer_runtime": trainer_runtime,
        })
        logged_model = mlflow.initialize_logged_model(
            name="model",
            tags={"flavor": "keras", "training_backend": "trainjob", "trainjob_name": job_name},
        )
        model_id = logged_model.model_id

        # Same inputs as the model's Keras inputs: one array per feature column.
        with open(train_data.path, "rb") as f:
            X_train, y_train = pd.read_pickle(f)
        with open(val_data.path, "rb") as f:
            X_val, y_val = pd.read_pickle(f)
        source = CodeDatasetSource(tags=context_registry.resolve_tags())

        def _dataset(X, y, name):
            return mlflow.data.from_numpy(
                features={column: X[[column]].to_numpy() for column in X.columns},
                targets=np.asarray(y),
                source=source,
                name=name,
            )

        train_dataset = _dataset(X_train, y_train, f"{model_name}-train")
        val_dataset = _dataset(X_val, y_val, f"{model_name}-validation")
        mlflow.log_input(train_dataset, context="train", model=LoggedModelInput(model_id=model_id))
        mlflow.log_input(val_dataset, context="eval", model=LoggedModelInput(model_id=model_id))
        print(f"MLflow datasets: {train_dataset.name} digest={train_dataset.digest}, "
              f"{val_dataset.name} digest={val_dataset.digest}")

        # history.json holds one value per epoch; val_* metrics come from the
        # validation data, the rest from the training data.
        num_epochs = max((len(values) for values in history.values()), default=0)
        for epoch in range(num_epochs):
            train_metrics = {k: v[epoch] for k, v in history.items() if not k.startswith("val_") and epoch < len(v)}
            val_metrics = {k: v[epoch] for k, v in history.items() if k.startswith("val_") and epoch < len(v)}
            if train_metrics:
                mlflow.log_metrics(train_metrics, step=epoch, model_id=model_id, dataset=train_dataset)
            if val_metrics:
                mlflow.log_metrics(val_metrics, step=epoch, model_id=model_id, dataset=val_dataset)

        MlflowClient().log_model_artifact(model_id, trained_model.path)
        mlflow.finalize_logged_model(model_id, "READY")
        trained_model.metadata["mlflow_model_id"] = model_id
    print(f"Logged TrainJob parameters, {num_epochs} epoch(s) of metrics, datasets, "
          f"and LoggedModel {model_id} to MLflow")
