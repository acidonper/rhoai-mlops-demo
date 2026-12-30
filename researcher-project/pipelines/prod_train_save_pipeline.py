import os

# kfp imports
import kfp
import kfp.dsl as dsl
from kfp.dsl import (
    component,
    Input,
    Output,
    Dataset,
    Metrics,
)
from kfp import kubernetes

# Component imports
from fetch_data import fetch_data
from data_validation import validate_data
from data_preprocessing import preprocess_data
from train_model import train_model, convert_keras_to_onnx
from train_model_trainjob import train_model_trainjob
from evaluate_model import evaluate_keras_model_performance, validate_onnx_model
from save_model import push_to_model_registry

######### Pipeline definition #########

data_connection_secret_name_pipelines = 'aws-connection-pipelines'
data_connection_secret_name_models = 'aws-connection-models'

_SERVICE_CA_BUNDLE = '/var/run/secrets/kubernetes.io/serviceaccount/service-ca.crt'

# In-cluster address published by the MLflow operator on the shared server.
# status.address.url is https://mlflow.<applications-namespace>.svc:8443/mlflow.
_MLFLOW_TRACKING_URI = 'https://mlflow.redhat-ods-applications.svc:8443/mlflow'

# Kueue LocalQueue for the training step, read when the pipeline is compiled.
# A pipeline parameter cannot be used here: the @dsl.pipeline body runs at
# compile time, where parameters are placeholders, and kfp-kubernetes
# add_pod_label only accepts literal strings. The Tekton task
# execute-ds-pipeline exports KUEUE_QUEUE_NAME before compiling.
_KUEUE_QUEUE_NAME = os.environ.get('KUEUE_QUEUE_NAME', '').strip()

# Resources for the train_model step (CPU and memory only, no GPU).
_TRAINING_CPU_REQUEST = '1'
_TRAINING_CPU_LIMIT = '2'
_TRAINING_MEMORY_REQUEST = '4G'
_TRAINING_MEMORY_LIMIT = '8G'

# How the training step is scheduled, read at compile time like the queue name.
#   none           train_model runs in the KFP pod with standard scheduling.
#   kueue          train_model runs in the KFP pod, labeled with the LocalQueue.
#   kueue+trainer  train_model_trainjob launches a Kubeflow Trainer v2 TrainJob
#                  labeled with the LocalQueue; the resources above apply to
#                  the TrainJob node.
# The Tekton task execute-ds-pipeline exports TRAINING_MODE (the ops chart
# value `scheduling`), plus TRAINER_RUNTIME and TRAINER_IMAGE for
# kueue+trainer. Unset TRAINING_MODE means kueue when KUEUE_QUEUE_NAME is set
# (workbench submits), otherwise none.
_TRAINING_MODES = ('none', 'kueue', 'kueue+trainer')
_TRAINING_MODE = os.environ.get('TRAINING_MODE', '').strip() or ('kueue' if _KUEUE_QUEUE_NAME else 'none')
_TRAINER_RUNTIME = os.environ.get('TRAINER_RUNTIME', '').strip() or 'torch-distributed'
_TRAINER_IMAGE = os.environ.get('TRAINER_IMAGE', '').strip() or 'tensorflow/tensorflow:2.21.0'
_TRAINJOB_TIMEOUT_SECONDS = 3600
if _TRAINING_MODE not in _TRAINING_MODES:
    raise ValueError(f"TRAINING_MODE must be one of {_TRAINING_MODES}, got {_TRAINING_MODE!r}")
if _TRAINING_MODE != 'none' and not _KUEUE_QUEUE_NAME:
    raise ValueError(f"TRAINING_MODE {_TRAINING_MODE!r} needs KUEUE_QUEUE_NAME")

def configure_pipeline_task(task):
    """Env shared by the KFP launcher and the component process.

    The launcher downloads artifacts with aws-sdk-go-v2 before user code runs.
    NooBaa (s3.openshift-storage.svc) drops HTTP/2 connections and rejects the
    SDK's default checksum mode. Both show up as GetObject EOF after retries.
    """
    task.set_env_variable('AWS_CA_BUNDLE', _SERVICE_CA_BUNDLE)
    task.set_env_variable('REQUESTS_CA_BUNDLE', _SERVICE_CA_BUNDLE)
    task.set_env_variable('GODEBUG', 'http2client=0')
    task.set_env_variable('AWS_REQUEST_CHECKSUM_CALCULATION', 'when_required')
    task.set_env_variable('AWS_RESPONSE_CHECKSUM_VALIDATION', 'when_required')

def configure_mlflow_task(task):
    """Pod settings for steps that call MLflow from user code.

    Do not put MLFLOW_TRACKING_URI or MLFLOW_K8S_INTEGRATION on the pod.
    The Kubeflow launcher shares that environment and, when those variables
    are set, tries to close a nested MLflow run at task end. This pipeline
    does not create that run, so the launcher fails with
    "runID is required to update nested MLflow run". The component sets the
    tracking variables inside its own process instead.
    """
    configure_pipeline_task(task)

# Create pipeline
@dsl.pipeline(
  name='kfp-training-pipeline',
  description='We train an amazing model 🚂'
)
def training_pipeline(hyperparameters: dict, model_name: str, version: str, cluster_domain: str, model_storage_pvc: str, prod_flag: bool, mlflow_tracking_uri: str = _MLFLOW_TRACKING_URI, mlflow_experiment_id: str = "", mlflow_run_id: str = ""):
    ### 🐶 Fetch Data from GitHub
    fetch_task = fetch_data()
    kubernetes.use_secret_as_env(
        fetch_task,
        secret_name=data_connection_secret_name_models,
        secret_key_to_env={
            'AWS_S3_ENDPOINT': 'AWS_S3_ENDPOINT_MODEL',
            'AWS_ACCESS_KEY_ID': 'AWS_ACCESS_KEY_ID_MODEL',
            'AWS_SECRET_ACCESS_KEY': 'AWS_SECRET_ACCESS_KEY_MODEL',
            'AWS_S3_BUCKET': 'AWS_S3_BUCKET_MODEL',
            'AWS_DEFAULT_REGION': 'AWS_DEFAULT_REGION_MODEL',
        },
    )
    configure_pipeline_task(fetch_task)

    # Validate Data
    data_validation_task = validate_data(dataset = fetch_task.outputs["dataset"])
    configure_pipeline_task(data_validation_task)

    # Pre-process Data
    pre_processing_task = preprocess_data(in_data = fetch_task.outputs["dataset"])
    pre_processing_task.after(data_validation_task)
    configure_pipeline_task(pre_processing_task)

    # Train Keras model
    if _TRAINING_MODE == 'kueue+trainer':
        print(f"Training in a Trainer v2 TrainJob (runtime {_TRAINER_RUNTIME}) "
              f"queued on Kueue LocalQueue: {_KUEUE_QUEUE_NAME}")
        training_task = train_model_trainjob(
            train_data = pre_processing_task.outputs["train_data"],
            val_data = pre_processing_task.outputs["val_data"],
            hyperparameters = hyperparameters,
            model_name = model_name,
            mlflow_tracking_uri = mlflow_tracking_uri,
            mlflow_experiment_id = mlflow_experiment_id,
            mlflow_run_id = mlflow_run_id,
            kueue_queue_name = _KUEUE_QUEUE_NAME,
            trainer_runtime = _TRAINER_RUNTIME,
            trainer_image = _TRAINER_IMAGE,
            cpu_request = _TRAINING_CPU_REQUEST,
            cpu_limit = _TRAINING_CPU_LIMIT,
            memory_request = _TRAINING_MEMORY_REQUEST,
            memory_limit = _TRAINING_MEMORY_LIMIT,
            timeout_seconds = _TRAINJOB_TIMEOUT_SECONDS,
        )
        # The launcher stages data and reads the outputs through the pipelines bucket.
        kubernetes.use_secret_as_env(
            training_task,
            secret_name=data_connection_secret_name_pipelines,
            secret_key_to_env={
                'AWS_S3_ENDPOINT': 'AWS_S3_ENDPOINT',
                'AWS_ACCESS_KEY_ID': 'AWS_ACCESS_KEY_ID',
                'AWS_SECRET_ACCESS_KEY': 'AWS_SECRET_ACCESS_KEY',
                'AWS_S3_BUCKET': 'AWS_S3_BUCKET',
                'AWS_DEFAULT_REGION': 'AWS_DEFAULT_REGION',
            },
        )
        configure_mlflow_task(training_task)
        # The launcher pod waits for the TrainJob (Kueue queues the TrainJob,
        # not this pod), then loads the train/val data to log the MLflow
        # datasets, hence the memory.
        training_task.set_cpu_request('250m')
        training_task.set_cpu_limit('1')
        training_task.set_memory_request('1G')
        training_task.set_memory_limit('3G')
    else:
        training_task = train_model(
            train_data = pre_processing_task.outputs["train_data"],
            val_data = pre_processing_task.outputs["val_data"],
            scaler = pre_processing_task.outputs["scaler"],
            hyperparameters = hyperparameters,
            mlflow_tracking_uri = mlflow_tracking_uri,
            mlflow_experiment_id = mlflow_experiment_id,
            mlflow_run_id = mlflow_run_id,
        )
        configure_mlflow_task(training_task)
        # CPU-only training. Kueue admits the pod against these requests.
        training_task.set_cpu_request(_TRAINING_CPU_REQUEST)
        training_task.set_cpu_limit(_TRAINING_CPU_LIMIT)
        training_task.set_memory_request(_TRAINING_MEMORY_REQUEST)
        training_task.set_memory_limit(_TRAINING_MEMORY_LIMIT)

        if _TRAINING_MODE == 'kueue':
            print(f"Assigning task to Kueue LocalQueue: {_KUEUE_QUEUE_NAME}")
            kubernetes.add_pod_label(
                training_task,
                label_key="kueue.x-k8s.io/queue-name",
                label_value=_KUEUE_QUEUE_NAME,
            )
        else:
            print("TRAINING_MODE is none. Running with standard cluster scheduling.")


    # Convert Keras model to ONNX
    convert_task = convert_keras_to_onnx(keras_model = training_task.outputs["trained_model"])
    configure_pipeline_task(convert_task)

    # Evaluate Keras model performance
    model_evaluation_task = evaluate_keras_model_performance(
        model = training_task.outputs["trained_model"],
        test_data = pre_processing_task.outputs["test_data"],
        scaler = pre_processing_task.outputs["scaler"],
        label_encoder = pre_processing_task.outputs["label_encoder"],
        model_name = model_name,
        cluster_domain = cluster_domain,
        version = version, # Add version to force a rerun of this step every new version
        prod_flag = prod_flag,
    )
    kubernetes.use_field_path_as_env(
        model_evaluation_task,
        env_name='NAMESPACE',
        field_path='metadata.namespace'
    )
    configure_pipeline_task(model_evaluation_task)


    # Validate that the Keras -> ONNX conversion was successful
    model_validation_task = validate_onnx_model(
        keras_model = training_task.outputs["trained_model"],
        onnx_model = convert_task.outputs["onnx_model"],
        test_data = pre_processing_task.outputs["test_data"],
        scaler = pre_processing_task.outputs["scaler"],
    )
    configure_pipeline_task(model_validation_task)

    # Register model to the Model Registry
    register_model_task = push_to_model_registry(
        model_name = model_name, 
        version = version,
        cluster_domain = cluster_domain,
        prod_flag = prod_flag,
        hyperparameters = hyperparameters,
        mlflow_tracking_uri = mlflow_tracking_uri,
        mlflow_experiment_id = mlflow_experiment_id,
        mlflow_run_id = mlflow_run_id,
        keras_model = training_task.outputs["trained_model"],
        model = convert_task.outputs["onnx_model"],
        metrics = model_evaluation_task.outputs["metrics"],
        dataset = fetch_task.outputs["dataset"],
        scaler = pre_processing_task.outputs["scaler"],
        label_encoder = pre_processing_task.outputs["label_encoder"],
        training_dependencies = training_task.outputs["training_dependencies"],
    )
    kubernetes.use_secret_as_env(
        register_model_task,
        secret_name=data_connection_secret_name_pipelines,
        secret_key_to_env={
            'AWS_S3_ENDPOINT': 'AWS_S3_ENDPOINT',
            'AWS_ACCESS_KEY_ID': 'AWS_ACCESS_KEY_ID',
            'AWS_SECRET_ACCESS_KEY': 'AWS_SECRET_ACCESS_KEY',
            'AWS_S3_BUCKET': 'AWS_S3_BUCKET',
            'AWS_DEFAULT_REGION': 'AWS_DEFAULT_REGION',
        },
    )
    register_model_task.after(model_validation_task)
    configure_mlflow_task(register_model_task)

if __name__ == '__main__':
    metadata = {
        "hyperparameters": {
            "epochs": 3
        },
        "model_name": "jukebox",
        "version": "0.0.2",
        "cluster_domain": "<CLUSTER_DOMAIN>", # 👈 add your cluster domain here
        "model_storage_pvc": "jukebox-model-pvc",
        "prod_flag": False,
    }
    # To queue the training step through Kueue from a workbench, export
    # KUEUE_QUEUE_NAME (e.g. project01-lq) before running this script.
        
    namespace_file_path =\
        '/var/run/secrets/kubernetes.io/serviceaccount/namespace'
    with open(namespace_file_path, 'r') as namespace_file:
        namespace = namespace_file.read()

    kubeflow_endpoint =\
        f'https://ds-pipeline-dspa.{namespace}.svc:8443'

    sa_token_file_path = '/var/run/secrets/kubernetes.io/serviceaccount/token'
    with open(sa_token_file_path, 'r') as token_file:
        bearer_token = token_file.read()

    ssl_ca_cert =\
        '/var/run/secrets/kubernetes.io/serviceaccount/service-ca.crt'

    print(f'Connecting to Data Science Pipelines: {kubeflow_endpoint}')
    client = kfp.Client(
        host=kubeflow_endpoint,
        existing_token=bearer_token,
        ssl_ca_cert=ssl_ca_cert
    )

    client.create_run_from_pipeline_func(
        training_pipeline,
        arguments=metadata,
        experiment_name="kfp-training-pipeline",
        enable_caching=True
    )
