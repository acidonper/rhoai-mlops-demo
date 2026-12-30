#!/bin/bash

# Install ArgoCD Operator
oc create ns openshift-gitops-operator
oc create ns project01
oc label namespace openshift-gitops-operator argocd.argoproj.io/managed-by=openshift-gitops
oc label namespace project01 opendatahub.io/dashboard-enabled=true
# Red Hat build of Kueue only manages namespaces with this label (managedJobsNamespaceSelector)
oc label namespace project01 kueue.openshift.io/managed=true
# The OpenShift AI dashboard defaults disableKueue to true and then shows
# "Kueue is disabled in this cluster" on Kueue-managed projects
oc patch odhdashboardconfig odh-dashboard-config -n redhat-ods-applications --type merge \
  -p '{"spec":{"dashboardConfig":{"disableKueue":false,"disableProjectScoped":false}}}'
oc apply -f 00-GitOps-Operator.yaml
sleep 60

# Install ArgoCD Application
oc apply -f 01-application-project.yaml

# Install ArgoCD Application
oc apply -f 02-application-registry.yaml

# Install ArgoCD Application
oc apply -f 03-application-mlflow.yaml

# Label the namespaces
oc label namespace rhoai-model-registries argocd.argoproj.io/managed-by=openshift-gitops
oc label namespace redhat-ods-applications argocd.argoproj.io/managed-by=openshift-gitops
oc label namespace project01 argocd.argoproj.io/managed-by=openshift-gitops
oc create clusterrolebinding openshift-gitops-argocd-application-controller-cluster-admin \
  --clusterrole=cluster-admin \
  --serviceaccount=openshift-gitops:openshift-gitops-argocd-application-controller

# Install the JobSet Operator (required by the OpenShift AI trainer component, Kubeflow Trainer v2)
oc create ns openshift-jobset-operator
# Only one OperatorGroup per namespace: keep an existing one
if [ -z "$(oc get operatorgroup -n openshift-jobset-operator -o name)" ]; then
  oc apply -f 04-JobSet-OperatorGroup.yaml
fi
oc apply -f 05-JobSet-Subscription.yaml

# Enable the JobSet controller once the operator has registered its CRD
for i in $(seq 1 60); do
  oc get crd jobsetoperators.operator.openshift.io >/dev/null 2>&1 && break
  sleep 5
done
oc apply -f 06-JobSetOperator.yaml