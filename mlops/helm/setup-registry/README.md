# setup-registry

Chart `ocp-setup-registry`. Application `ocp-setup-registry` in `openshift-gitops` renders it with destination namespace `rhoai-model-registries`. Every template also sets that namespace explicitly.

The chart installs one shared MySQL 8.0.3 server and one `ModelRegistry` per name in `values.yaml`. Each registry uses a database of that same name on `registry-db.rhoai-model-registries.svc.cluster.local`.

## Prerequisites

- An OpenShift cluster and `oc` logged in as a cluster admin.
- The OpenShift AI model registry component, so the namespace `rhoai-model-registries` already exists. This chart does not create that namespace, and Application `ocp-setup-registry` does not set `CreateNamespace`.
- OpenShift GitOps. [`../../ocp/setup.sh`](../../ocp/setup.sh) subscribes to `openshift-gitops-operator` and applies the Application.
- Each entry in `namespaces` must already be a project namespace when you rely on the RoleBindings. The chart does not create those projects. [`../../ocp/setup.sh`](../../ocp/setup.sh) creates `project01` only.

## Run

From [`../../ocp`](../../ocp):

```bash
./setup.sh
```

The registry Application is [`../../ocp/02-application-registry.yaml`](../../ocp/02-application-registry.yaml). It tracks `feature/muti-model-registry` of `https://github.com/acidonper/rhoai-mlops-demo.git` at path `mlops/helm/setup-registry`, destination namespace `rhoai-model-registries`, and syncs automatically with prune and self-heal.

This chart has no test command.

## Resources

| Template | Resource |
| --- | --- |
| `templates/mysql-pvc.yaml` | PVC `metadata-mysql` (10Gi, `ReadWriteOnce`) |
| `templates/mysql-model-registry-db-parameters.yaml` | ConfigMap `registry-db-parameters` (`MYSQL_DATABASE=metadb`, port `3306`) |
| `templates/mysql-secret.yaml` | Secret `registry-db` with `MYSQL_ROOT_PASSWORD` and `MYSQL_USER_NAME` |
| `templates/mysql-deployment.yaml` | Deployment `registry-db`, one replica, image `mysql:8.0.3` |
| `templates/mysql-service.yaml` | Service `registry-db` on port `3306` |
| `templates/mysql-create-databases-job.yaml` | Job `registry-db-create-databases` |
| `templates/model-registry-secret.yaml` | Secret `registry-db-<namespace>-secret` (`database-user`, `database-password`) for each namespace |
| `templates/model-registry.yaml` | `ModelRegistry` `<namespace>-registry` and Role `service-viewer-<namespace>` for each namespace |
| `templates/rbac.yaml` | Role `model-registry-client-role` in `rhoai-model-registries`, and RoleBindings there for ServiceAccounts `pipeline-runner-dspa` and `pipeline` in each project namespace |
| `templates/model-registry-rbac.yaml` | Role `gitops-model-registry-manager` bound to `openshift-gitops:openshift-gitops-argocd-application-controller` |

`MYSQL_DATABASE=metadb` is the database the MySQL image creates on first start. The readiness probe checks that database. Registries do not use it. The Job creates one database per entry in `namespaces`, and each `ModelRegistry` sets `mysql.database` to that same name. `skipDBCreation` is `false`, so the model registry operator may create the database as well. The Job statement is `CREATE DATABASE IF NOT EXISTS`.

The Job is a Helm `post-install` and `post-upgrade` hook and an Argo CD `PostSync` hook, with delete policy `before-hook-creation`. On each sync it is replaced, waits until `mysql --protocol=TCP` can run `SELECT 1` against `registry-db`, then creates the databases. The client image is `mysql:8.0.3`, which provides `mysql` and does not provide `mysqladmin`. The Job reads `MYSQL_USER_NAME` and `MYSQL_ROOT_PASSWORD` from Secret `registry-db`. Istio injection is disabled on the MySQL pod and on the Job pod.

In the `ModelRegistry` spec the REST `serviceRoute` is disabled, the kube-rbac-proxy route is enabled, gRPC listens on `9090`, and REST listens on `8080`. Notebooks and the training pipeline call `https://<namespace>-registry-rest.<cluster-domain>`. The database user in the registry spec is `root`. The password comes from key `database-password` of Secret `registry-db-<namespace>-secret`.

Role `service-viewer-<namespace>` can `get`, `list`, and `watch` Services in `rhoai-model-registries`. When `workbenches` is non-empty, the chart adds one RoleBinding per entry in each project namespace. The subject is that ServiceAccount. The RoleBinding `roleRef` name is `service-viewer`.

Role `model-registry-client-role` can `get`, `list`, and `watch` Services, ConfigMaps, and Secrets, and can `get`, `list`, `watch`, `create`, `update`, and `patch` `modelregistry.opendatahub.io` resources. The two RoleBindings grant that role to `pipeline-runner-dspa` and `pipeline` in each project namespace.

## Values

| Key | Role |
| --- | --- |
| `namespaces` | Project names. Each entry is a MySQL database, a `ModelRegistry` named `<entry>-registry`, and the namespace of the pipeline and workbench ServiceAccounts. The sample values are `asier` and `project01`. |
| `workbenches` | ServiceAccount names that receive a RoleBinding in `rhoai-model-registries`. Empty in `values.yaml`. |

## Lab password

The MySQL Secrets in this chart use the lab password `test` and the user `root`. Replace them before using the registry outside this demo.

## Author

Asier Cidon @RedHat
