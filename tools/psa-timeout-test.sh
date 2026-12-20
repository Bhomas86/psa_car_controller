#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

stack=/opt/stacks/psa_car_controller
svc=psa_car_controller
original=flobz/psa_car_controller:latest
commit=e44e7c61ebf62d70225a50481bf431950ed53d7d
base_tag=psa-car-controller-local:base-${commit:0:7}
test_tag=psa-car-controller-local:timeout-${commit:0:7}
pkg=/usr/local/lib/python3.11/dist-packages/psa_car_controller
dest=/root/psa-backup/timeout-test-$(date +%Y%m%d_%H%M%S)
cd "$stack"
dc=(docker compose -f compose.yaml)

echo "=== Aktuellen Container prüfen ==="
cid=$("${dc[@]}" ps -q "$svc")
test -n "$cid"
test "$(docker inspect -f '{{.State.Running}}' "$cid")" = true
test "$(docker inspect -f '{{.Config.Image}}' "$cid")" = "$original"
base_id=$(docker inspect -f '{{.Image}}' "$cid")
config=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/config"}}{{.Source}}{{end}}{{end}}' "$cid")
test -d "$config"
version=$(docker exec "$cid" python3 -c 'from importlib.metadata import version;print(version("psa-car-controller"))')
test "$version" = "3.7.10"
docker exec -i "$cid" sha256sum -c - <<CHECKSUMS
6c2a7cdcac2de1c37a41db5ee10c2ca9cd8b4acaee5c82f96bf3aef647093d1e  $pkg/psacc/application/psa_client.py
1ec3e969d4712a5ef074851ce6a792188d1e39fb2f45443da8936e9798b8280c  $pkg/web/view/api.py
41bdc6f4a282420b420c9277f9563a8128ca3db8597caa199a96499dec6b9a11  $pkg/psacc/application/charge_control.py
CHECKSUMS
mkdir -p "$dest/build"
cp -a compose.yaml "$dest/compose.original.yaml"
docker image tag "$base_id" "$base_tag"

echo "=== Fix vom geprüften GitHub-Commit laden ==="
url="https://raw.githubusercontent.com/Bhomas86/psa_car_controller/$commit"
cd "$dest/build"
curl -fsSL --retry 2 "$url/psa_car_controller/psacc/application/psa_client.py" -o psa_client.py
curl -fsSL --retry 2 "$url/psa_car_controller/web/view/api.py" -o api.py
curl -fsSL --retry 2 "$url/psa_car_controller/psacc/application/charge_control.py" -o charge_control.py
curl -fsSL --retry 2 "$url/tests/test_vehicle_status_retry.py" -o test_vehicle_status_retry.py
sha256sum -c - <<'CHECKSUMS'
e3c65cd9bcfc267fe000732d65239830fa13082c27ce814130c9a4b7e6faef5f  psa_client.py
e26fc5bc982ed151bcb3dd9085dd8a5f2a2cb0c2ec080472b21b7a8117569e26  api.py
6238ffe5d27124fbc14aa89a431c389dadc0f2ced9208de6e6a200a2d080c280  charge_control.py
b01ad2c3c1110fdf97f92b123937c6bd063ad2243c41c81b0cfc3e890acbc963  test_vehicle_status_retry.py
CHECKSUMS
cat > Dockerfile <<DOCKERFILE
FROM $base_tag
COPY psa_client.py $pkg/psacc/application/psa_client.py
COPY api.py $pkg/web/view/api.py
COPY charge_control.py $pkg/psacc/application/charge_control.py
COPY test_vehicle_status_retry.py /opt/psacc-tests/test_vehicle_status_retry.py
DOCKERFILE
docker build --network=none --pull=false -t "$test_tag" .

echo "=== Regressionstests ohne Netzwerk und Fahrzeugzugriff ==="
docker run --rm --network none --entrypoint python3 -w /tmp "$test_tag" -m unittest discover -s /opt/psacc-tests -v

echo "=== Compose-Änderung vorbereiten ==="
cd "$stack"
python3 - "$dest" "$test_tag" "$base_tag" <<'PY'
import re
import sys
from pathlib import Path
dest, test_tag, base_tag = sys.argv[1:]
original = Path(dest, "compose.original.yaml").read_text()
pattern = r'(?m)^([ \t]*image:[ \t]*)["\']?flobz/psa_car_controller:latest["\']?([ \t]*(?:#.*)?)$'
for filename, image in (("compose.test.yaml", test_tag), ("compose.rollback.yaml", base_tag)):
    edited, n = re.subn(pattern, lambda m: m[1]+image+m[2], original)
    if n != 1:
        raise SystemExit("Unerwartete Compose-Struktur. Keine Änderung durchgeführt.")
    Path(dest, filename).write_text(edited)
PY
"${dc[@]}" config --format json > "$dest/original.json"
docker compose --project-directory "$stack" -f "$dest/compose.test.yaml" config --format json > "$dest/test.json"
python3 - "$dest" "$svc" "$test_tag" <<'PY'
import json
import sys
from pathlib import Path
dest, service, image = sys.argv[1:]
a = json.loads(Path(dest, "original.json").read_text())
b = json.loads(Path(dest, "test.json").read_text())
assert b["services"][service]["image"] == image
a["services"][service]["image"] = image
assert a == b, "Compose-Konfiguration unterscheidet sich außer beim Image."
print("Nur das Image wird geändert.")
PY
rm "$dest/original.json" "$dest/test.json"

cat > "$dest/rollback.sh" <<ROLLBACK
#!/usr/bin/env bash
set -Eeuo pipefail
cd "$stack"
docker compose -f compose.yaml stop "$svc"
cp -a "$dest/compose.rollback.yaml" compose.yaml
docker compose -f compose.yaml up -d --no-deps --force-recreate --pull never "$svc"
docker compose -f compose.yaml ps "$svc"
ROLLBACK
chmod 700 "$dest/rollback.sh"

echo "=== Laufende Konfiguration sichern und Test starten ==="
rollback_on_failure() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        echo "Testinstallation fehlgeschlagen. Wechsel auf das gesicherte Image."
        bash "$dest/rollback.sh" || echo "Automatischer Rückwechsel fehlgeschlagen."
    fi
    exit "$rc"
}
trap rollback_on_failure EXIT
"${dc[@]}" stop "$svc"
tar -C "$config" -czf "$dest/config.tar.gz" .
gzip -t "$dest/config.tar.gz"
cp "$dest/compose.test.yaml" compose.yaml
"${dc[@]}" up -d --no-deps --force-recreate --pull never "$svc"

echo "=== Weboberfläche prüfen ==="
ready=false
for attempt in $(seq 1 36); do
    if curl -fsS --max-time 3 -o /dev/null http://127.0.0.1:5000/; then
        ready=true
        break
    fi
    sleep 5
done
test "$ready" = true
newcid=$("${dc[@]}" ps -q "$svc")
test "$(docker inspect -f '{{.Image}}' "$newcid")" = "$(docker image inspect -f '{{.Id}}' "$test_tag")"
trap - EXIT
"${dc[@]}" ps "$svc"
echo "=== Testimage läuft ==="
echo "Backup: $dest"
echo "Rückwechsel: sudo bash $dest/rollback.sh"
