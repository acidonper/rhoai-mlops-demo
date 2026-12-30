# Training pipeline

Kubeflow pipeline `kfp-training-pipeline` in [`prod_train_save_pipeline.py`](prod_train_save_pipeline.py). It repeats the notebook flow on the project pipeline server (`dspa`): fetch the jukebox tables, validate them, preprocess, train, convert to ONNX, evaluate, check that ONNX matches Keras, and register the model.

## Steps

| Step | Module | What it does |
| --- | --- | --- |
| `fetch_data` | `fetch_data.py` | Downloads `datasets/song_properties.parquet` and `datasets/song_rankings.parquet`, merges them on `spotify_id`, and writes a CSV dataset. |
| `validate_data` | `data_validation.py` | Fails when the dataset path is missing. |
| `preprocess_data` | `data_preprocessing.py` | Drops empty rows, splits train, validation, and test, and writes the scaler and label encoder. |
| `train_model` | `train_model.py` | Trains the Keras network, records `pip freeze` output, and autologs parameters, epoch metrics, and the model to MLflow. |
| `convert_keras_to_onnx` | `train_model.py` | Converts the trained model to ONNX. |
| `evaluate_keras_model_performance` | `evaluate_model.py` | Scores the full test set and fails at or below `0.01`. |
| `validate_onnx_model` | `evaluate_model.py` | Asserts ONNX and Keras predictions match. |
| `push_to_model_registry` | `save_model.py` | Stores the artifacts, registers `jukebox` as ONNX format version `1`, and logs that ONNX file as an MLflow logged model. |

## Training modes

`TRAINING_MODE` picks the training step when the pipeline is compiled. The Tekton task `execute-ds-pipeline` sets it from `scheduling` in [`../mlops/ops/values.yaml`](../mlops/ops/values.yaml). With `kueue` and `kueue+trainer` it also sets `KUEUE_QUEUE_NAME` (`kueue.localQueue`, default `<namespace>-lq`), and with `kueue+trainer` it sets `TRAINER_RUNTIME` and `TRAINER_IMAGE`. With `none` the chart renders no Kueue parameters or variables. Unset `TRAINING_MODE` means `kueue` when `KUEUE_QUEUE_NAME` is set, otherwise `none`.

| Mode | Step | Kueue sees |
| --- | --- | --- |
| `none` | `train_model` trains in the KFP pod | Nothing; standard Kubernetes scheduling |
| `kueue` | `train_model` trains in the KFP pod | That pod, labeled with `KUEUE_QUEUE_NAME` |
| `kueue+trainer` | `train_model_trainjob` (`train_model_trainjob.py`) launches a Kubeflow Trainer v2 `TrainJob` and waits for it | The `TrainJob`, labeled with `KUEUE_QUEUE_NAME` |

`kueue` and `kueue+trainer` fail at compile time when `KUEUE_QUEUE_NAME` is empty.

In `kueue+trainer` the launcher uploads the preprocessed data to `trainjobs/<job>/input/` in the pipelines bucket, creates `TrainJob` `kfp-train-<id>` on ClusterTrainingRuntime `TRAINER_RUNTIME` (default `torch-distributed`) with image `TRAINER_IMAGE` (default `tensorflow/tensorflow:2.21.0`), one node, and the `_TRAINING_*` CPU and memory values. The TrainJob trains the same Keras model and writes the model, `history.json`, and `pip freeze` output to `trainjobs/<job>/output/`. The launcher prints the TrainJob pod logs, returns the same `trained_model` and `training_dependencies` artifacts as `train_model`, and logs to MLflow what Keras autolog logs in `train_model` (the TrainJob pod has no MLflow access): a LoggedModel named `model` holding the `.keras` file, the training and validation data as `train` and `eval` dataset inputs linked to that model (`<model_name>-train`, `<model_name>-validation`), and the per-epoch metrics with `step` = epoch, linked to the model and to their dataset (`val_*` to validation, the rest to training). The LoggedModel ID is stored as `mlflow_model_id` on the `trained_model` artifact. With no experiment ID it uses the experiment named after `model_name`, like `push_to_model_registry`. TrainJobs are kept after the run for inspection.

Requirements for `kueue+trainer`:

- Kubeflow Trainer v2 installed (the OpenShift AI `trainer` component, which needs the JobSet operator and its `JobSetOperator` CR `cluster`), and the ClusterTrainingRuntime named in `kueue.trainer.runtime`.
- RoleBinding `pipeline-runner-dspa-trainjob-editor` from [`mlops/helm/setup-project`](../../mlops/helm/setup-project/README.md).
- `trainjob` in the Kueue integrations and the project namespace labeled `kueue.openshift.io/managed=true`.

To submit from a workbench in this mode, export `TRAINING_MODE=kueue+trainer` and `KUEUE_QUEUE_NAME` before `python prod_train_save_pipeline.py`.

## Connections

`fetch_data` reads the models connection. The pipeline mounts `aws-connection-models` with these environment names:

| Secret key | Variable in the component |
| --- | --- |
| `AWS_S3_ENDPOINT` | `AWS_S3_ENDPOINT_MODEL` |
| `AWS_ACCESS_KEY_ID` | `AWS_ACCESS_KEY_ID_MODEL` |
| `AWS_SECRET_ACCESS_KEY` | `AWS_SECRET_ACCESS_KEY_MODEL` |
| `AWS_S3_BUCKET` | `AWS_S3_BUCKET_MODEL` |
| `AWS_DEFAULT_REGION` | `AWS_DEFAULT_REGION_MODEL` |

`push_to_model_registry` reads `aws-connection-pipelines` as `AWS_S3_ENDPOINT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET`, and `AWS_DEFAULT_REGION`.

The registration step always mounts `model_storage_pvc` at `/models`. `prod_flag` selects where the artifacts are stored:

- `false`: upload the ONNX model, scaler, and label encoder to the pipelines bucket and register that S3 URI. Notebook 2 uploads to the models bucket; this path uses the pipelines connection.
- `true`: copy the ONNX model, Keras model, scaler, label encoder, and frozen requirements onto that PVC, and register the URI `to-be-updated`.

The registry address is `https://<namespace>-registry-rest.<cluster_domain>`. `<namespace>` is the first segment of the pod namespace. With `prod_flag` true, that segment gains a `-prod` suffix, so a run in `project01` talks to `project01-prod-registry`.

## MLflow

`train_model` and `push_to_model_registry` talk to MLflow. Training autologs the Keras fit. The register step logs the ONNX file as an MLflow 3 logged model. The evaluation step does not write runs, traces, or metrics.

The training and register steps set these variables inside the component process, not on the pod:

| Variable | Value |
| --- | --- |
| `MLFLOW_TRACKING_URI` | pipeline argument `mlflow_tracking_uri`, default `https://mlflow.redhat-ods-applications.svc:8443/mlflow` |
| `MLFLOW_TRACKING_AUTH` | `kubernetes-namespaced` |
| `MLFLOW_K8S_INTEGRATION` | `true` |
| `MLFLOW_TRACKING_INSECURE_TLS` | `false` |

Putting `MLFLOW_TRACKING_URI` and `MLFLOW_K8S_INTEGRATION` on the pod makes the Kubeflow launcher close a nested MLflow run at task end. This pipeline does not create that run, and the task then fails with `runID is required to update nested MLflow run`. `REQUESTS_CA_BUNDLE` stays on the service CA, so the client verifies the tracking server certificate.

Logged files go to the bucket `mlflow-artifacts`. The pod's `AWS_ACCESS_KEY_ID` is the pipelines bucket key, and MLflow's client would send it to public AWS. Before logging, both steps read Secret `mlflow-artifacts` in `redhat-ods-applications`, then set `MLFLOW_S3_ENDPOINT_URL` to the NooBaa endpoint and `MLFLOW_BOTO_CLIENT_ADDRESSING_STYLE` to `path`. The `setup-mlflow` chart grants `pipeline-runner-dspa` get on that Secret. Sync that chart before the next run.

Pipeline arguments `mlflow_experiment_id` and `mlflow_run_id` choose where those steps write. An empty argument keeps `MLFLOW_EXPERIMENT_ID` and `MLFLOW_RUN_ID` from the pod, which is the nested run the Kubeflow MLflow plugin created for that task. A non-empty argument replaces the matching variable for both steps.

Before `fit`, the training step calls `mlflow.set_workspace("project01")` and `mlflow.autolog()`. When an experiment ID is set, it also calls `mlflow.set_experiment` with that ID. When a run ID is set, `fit` runs inside `mlflow.start_run(run_id=...)`, so Keras writes the optimizer, the loss, the epoch count, and the training and validation metrics to that run.

The register step uses the same two IDs. With a run ID it resumes that run. With only an experiment ID it opens a run named with the pipeline version in that experiment. With neither ID it opens that run in the experiment named after `model_name`. On that run it:

- builds an MLflow dataset from the fetched song table
- logs the ONNX file with `name` set to `model_name`, the training hyperparameters, the pipeline version, and `prod`
- passes two scaled feature rows as the input example
- links accuracy, weighted precision, recall, and F1 to that logged model and to the song dataset

Open the experiment under **Develop & train > Experiments (MLflow)** and compare logged models by those metrics. The Kubeflow model registry metadata for the version includes `mlflow_model_id`. Accuracy still fails the evaluation step at or below `0.01`.

## Submit a run

Run this inside the project, from a workbench whose service account can reach `https://ds-pipeline-dspa.<namespace>.svc:8443`. The `__main__` block reads the pod namespace and service-account token.

Set `cluster_domain` in the `metadata` dict (the apps domain, such as `apps.example.com`). The other lab arguments are model name `jukebox`, version `0.0.2`, PVC `jukebox-model-pvc`, `prod_flag` `False`, and `epochs` `2`.

```bash
python prod_train_save_pipeline.py
```

The run is created in the experiment `kfp-training-pipeline` with caching enabled.

Upload the two parquet files to the models bucket before the first run. Local copies are in [`../datasets`](../datasets). The fetch test in [`tests/README.md`](tests/README.md) uses the same objects and the same `*_MODEL` variables.
