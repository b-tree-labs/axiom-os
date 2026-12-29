# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The cluster base on a real cluster: install it, check the contract, use it.

ADR-215 layer 2 at the small size, on a K3D cluster this script creates and
deletes (and nothing else). It never changes the default kubeconfig: the
cluster's kubeconfig is a file in a temporary directory.

1. Install ``infra/charts/axiom-cluster`` with ``values-small.yaml`` and wait.
2. ``python -m axiom.infra.deploy.cluster_contract`` must pass.
3. Use each name the way the application will: a PostgreSQL ``Cluster`` on
   ``axiom-fast`` becomes ready and answers a query; a Secret written to the
   store's namespace reaches another namespace through an ``ExternalSecret`` on
   the store ``axiom``; and a pod given the store entry ``object-store`` writes
   an object to every bucket, reads it back, and is refused without the keys.

Usage: cluster_base_smoke.py [--keep]   (needs docker, k3d, helm, kubectl)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHART = HERE.parent / "charts" / "axiom-cluster"
NAME = "axiom-cluster-smoke"
NAMESPACE = "axiom-system"
#: The operator's own PostgreSQL image. It proves the operator and the storage
#: class, not the extensions: an image with TimescaleDB and pgvector built for
#: CloudNativePG is follow-up work (ADR-215), until then the medallion role
#: keeps its own database image.
PG_IMAGE = "ghcr.io/cloudnative-pg/postgresql:16"


def sh(
    *a: str, env: dict | None = None, check: bool = True, timeout: int = 900
) -> subprocess.CompletedProcess:
    r = subprocess.run(list(a), text=True, capture_output=True, env=env, timeout=timeout)
    if check and r.returncode:
        raise SystemExit(
            f"`{' '.join(a[:4])}` failed ({r.returncode}):\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}"
        )
    return r


def wait_for(what: str, probe, timeout_s: int = 600, every_s: float = 5) -> None:
    end = time.time() + timeout_s
    while time.time() < end:
        if probe():
            print(f"ok: {what}")
            return
        time.sleep(every_s)
    raise SystemExit(f"timed out after {timeout_s}s waiting for {what}")


def volume_slots(topology: dict) -> str:
    """One line from the SeaweedFS master's ``/dir/status``: how many volumes the
    servers may hold, how many are left, and which bucket holds the rest."""
    topo = topology.get("Topology", {})
    held = [
        f"{layout.get('collection') or '(none)'}={len(layout.get('writables') or [])}"
        for layout in topo.get("Layouts") or []
    ]
    return (
        f"volume slots: max {topo.get('Max')}, free {topo.get('Free')}; "
        f"writable volumes by collection: {', '.join(held) or 'none'}"
    )


def object_store_state(k) -> str:
    """The master's view of the volume servers, and the disk they sit on."""
    master = f"/api/v1/namespaces/{NAMESPACE}/pods/base-seaweedfs-master-0:9333/proxy/dir/status"
    r = k("get", "--raw", master, check=False)
    try:
        slots = volume_slots(json.loads(r.stdout))
    except ValueError:
        slots = f"volume slots: the master did not answer: {r.stdout[-500:]}{r.stderr[-500:]}"
    df = k(
        "exec", "-n", NAMESPACE, "base-seaweedfs-volume-0", "--", "df", "-m", "/data1", check=False
    )
    return f"{slots}\n{(df.stdout + df.stderr).strip()}"


def object_store_logs(k) -> str:
    """Every SeaweedFS server's log. Only the volume server logs to its output;
    the others log to files under /logs, which ``kubectl logs`` never shows."""
    out = [object_store_state(k)]
    for workload in (
        "statefulset/base-seaweedfs-master",
        "statefulset/base-seaweedfs-filer",
        "deployment/base-seaweedfs-s3",
    ):
        r = k(
            "exec", "-n", NAMESPACE, workload, "--", "sh", "-c", "tail -n 60 /logs/*.INFO",
            check=False,
        )  # fmt: skip
        out.append(f"--- {workload}\n{(r.stdout + r.stderr)[-8000:]}")
    r = k("logs", "-n", NAMESPACE, "statefulset/base-seaweedfs-volume", "--tail=60", check=False)
    out.append(f"--- statefulset/base-seaweedfs-volume\n{(r.stdout + r.stderr)[-8000:]}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--keep", action="store_true", help="leave the cluster running for inspection")
    args = ap.parse_args(argv)

    work = Path(tempfile.mkdtemp(prefix="axiom-cluster-smoke-"))
    env = {**os.environ, "KUBECONFIG": str(work / "kubeconfig")}
    k = lambda *a, **kw: sh("kubectl", *a, env=env, **kw)  # noqa: E731

    sh(
        "k3d",
        "cluster",
        "create",
        NAME,
        "--wait",
        "--no-lb",
        "--servers",
        "1",
        "--agents",
        "0",
        "--kubeconfig-update-default=false",
        "--kubeconfig-switch-context=false",
    )
    try:
        (work / "kubeconfig").write_text(sh("k3d", "kubeconfig", "get", NAME).stdout)

        # 1. The cluster base, at the small size.
        sh("helm", "dependency", "build", str(CHART), env=env)
        sh(
            "helm",
            "install",
            "base",
            str(CHART),
            "-n",
            NAMESPACE,
            "--create-namespace",
            "-f",
            str(CHART / "values-small.yaml"),
            "--wait",
            "--timeout",
            "12m",
            env=env,
            timeout=900,
        )
        print("ok: cluster base installed")

        # 2. The contract.
        contract = sh(
            sys.executable, "-m", "axiom.infra.deploy.cluster_contract", env=env, check=False
        )
        print(contract.stdout.rstrip())
        if contract.returncode:
            raise SystemExit("the cluster does not meet the contract")

        # 3a. Postgres on axiom-fast, through the operator.
        db = {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "metadata": {"name": "axiom-db", "namespace": "default"},
            "spec": {
                "instances": 1,
                "imageName": PG_IMAGE,
                "storage": {"storageClass": "axiom-fast", "size": "1Gi"},
                "resources": {
                    "requests": {"cpu": "100m", "memory": "256Mi"},
                    "limits": {"memory": "512Mi"},
                },
            },
        }
        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=json.dumps(db),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )

        def db_ready() -> bool:
            r = k("get", "cluster.postgresql.cnpg.io", "axiom-db", "-o", "json", check=False)
            if r.returncode:
                return False
            return json.loads(r.stdout).get("status", {}).get("readyInstances", 0) >= 1

        wait_for("Postgres cluster axiom-db ready on axiom-fast", db_ready, timeout_s=600)
        pvc = json.loads(k("get", "pvc", "-l", "cnpg.io/cluster=axiom-db", "-o", "json").stdout)
        classes = {p["spec"].get("storageClassName") for p in pvc["items"]}
        if classes != {"axiom-fast"}:
            raise SystemExit(f"the database's volume is on {classes}, not axiom-fast")
        q = k("exec", "axiom-db-1", "-c", "postgres", "--", "psql", "-tAc", "select 1")
        if q.stdout.strip() != "1":
            raise SystemExit(f"the database did not answer: {q.stdout}{q.stderr}")
        print("ok: the database answers, its volume is on axiom-fast")

        # 3b. A secret through the store axiom.
        k(
            "create",
            "secret",
            "generic",
            "smoke-credential",
            "-n",
            "axiom-secrets",
            "--from-literal=password=smoke-not-a-secret",
        )
        es = {
            "apiVersion": "external-secrets.io/v1",
            "kind": "ExternalSecret",
            "metadata": {"name": "smoke-credential", "namespace": "default"},
            "spec": {
                "refreshInterval": "10s",
                "secretStoreRef": {"kind": "ClusterSecretStore", "name": "axiom"},
                "target": {"name": "smoke-credential"},
                "data": [
                    {
                        "secretKey": "password",
                        "remoteRef": {"key": "smoke-credential", "property": "password"},
                    }
                ],
            },
        }
        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=json.dumps(es),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )

        def synced() -> bool:
            r = k("get", "secret", "smoke-credential", "-n", "default", "-o", "json", check=False)
            if r.returncode:
                return False
            value = json.loads(r.stdout).get("data", {}).get("password", "")
            return base64.b64decode(value).decode() == "smoke-not-a-secret"

        wait_for(
            "a secret reached another namespace through the store axiom", synced, timeout_s=180
        )

        # 3c. The object store, through its store entry, as a workload sees it.
        oes = {
            "apiVersion": "external-secrets.io/v1",
            "kind": "ExternalSecret",
            "metadata": {"name": "object-store", "namespace": "default"},
            "spec": {
                "refreshInterval": "10s",
                "secretStoreRef": {"kind": "ClusterSecretStore", "name": "axiom"},
                "target": {"name": "object-store"},
                "dataFrom": [{"extract": {"key": "object-store"}}],
            },
        }
        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=json.dumps(oes),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        wait_for(
            "the store entry object-store reached a workload namespace",
            lambda: (
                k("get", "secret", "object-store", "-n", "default", check=False).returncode == 0
            ),
            timeout_s=180,
        )
        print(f"object store before the first write: {object_store_state(k)}")
        probe = "\n".join(
            [
                "import os, boto3, botocore",
                "from botocore.config import Config",
                "e = os.environ['AXIOM_S3_ENDPOINT']",
                "path = Config(s3={'addressing_style': 'path'})",
                "s3 = boto3.client('s3', endpoint_url=e, region_name=os.environ['AXIOM_S3_REGION'], config=path)",
                "for b in os.environ['AXIOM_S3_BUCKETS'].split(','):",
                "    s3.put_object(Bucket=b, Key='smoke/hello.txt', Body=b'it lands here')",
                "    assert s3.get_object(Bucket=b, Key='smoke/hello.txt')['Body'].read() == b'it lands here'",
                "    print('wrote and read back an object in', b)",
                "anon = boto3.client('s3', endpoint_url=e, region_name='us-east-1',",
                "    config=Config(signature_version=botocore.UNSIGNED, s3={'addressing_style': 'path'}))",
                "try:",
                "    anon.put_object(Bucket='bronze', Key='smoke/anon.txt', Body=b'x')",
                "    raise SystemExit('an unsigned write was accepted')",
                "except botocore.exceptions.ClientError as exc:",
                "    print('unsigned write refused:', exc.response['Error']['Code'])",
                "print('OBJECT-STORE-OK')",
            ]
        )
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "object-store-probe", "namespace": "default"},
            "spec": {
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "probe",
                        "image": "python:3.12-slim",
                        "command": [
                            "sh",
                            "-c",
                            'pip install -q boto3 >/dev/null 2>&1 && python -c "$PROBE"',
                        ],
                        "env": [{"name": "PROBE", "value": probe}],
                        "envFrom": [{"secretRef": {"name": "object-store"}}],
                    }
                ],
            },
        }
        subprocess.run(
            ["kubectl", "apply", "-f", "-"],
            input=json.dumps(pod),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )

        def probed() -> bool:
            phase = k(
                "get", "pod", "object-store-probe", "-o", "jsonpath={.status.phase}", check=False
            ).stdout
            if phase == "Failed":
                logs = k("logs", "object-store-probe", check=False).stdout
                raise SystemExit(f"the object store probe failed:\n{logs}\n{object_store_logs(k)}")
            return phase == "Succeeded"

        wait_for("a workload wrote and read back an object in every bucket", probed, timeout_s=420)
        out = k("logs", "object-store-probe").stdout
        if "OBJECT-STORE-OK" not in out:
            raise SystemExit(f"the object store probe did not finish: {out}")
        print(out.strip())
        print(f"object store after the writes: {object_store_state(k)}")
        print("PASS: the small cluster base meets the contract and each name works")
        return 0
    except BaseException:
        for cmd in (
            ["get", "pods", "-A", "-o", "wide"],
            ["get", "events", "-A", "--sort-by=.lastTimestamp"],
        ):
            print(
                f"$ kubectl {' '.join(cmd)}\n{k(*cmd, check=False).stdout[-4000:]}", file=sys.stderr
            )
        raise
    finally:
        if not args.keep:
            sh("k3d", "cluster", "delete", NAME, check=False)


if __name__ == "__main__":
    sys.exit(main())
