#!/bin/bash
# A local demo tracker server for documentation screenshots: fake data only.
#   scripts/docs/demo_server.sh PORT [SAILORS]
# Runs in the foreground until killed. Event 1 "Demo Sailing Club" (admin
# password admin123, tracker password blank, manager password mgr) near
# Melbourne, with the Slalom course and SAILORS (default 6) simulated sailors,
# 1 support boat and live wind. Uses PORT (HTTP+UDP), PORT+1 (GT06), PORT+2 (JT808).
# The data dir is printed and removed on exit (set KEEP=1 to keep it).
set -e
PORT=${1:?port}; N=${2:-6}
R="$(cd "$(dirname "$0")/../.." && pwd)"
D=$(mktemp -d -p "${DOCS_WORK:-${TMPDIR:-/tmp}}" docsrv-$PORT-XXXX)
mkdir $D/shared
rsync -a "$R/WebUI/" $D/html/
cat > $D/events.json <<JSON
{"next_eid":2,"manager_password":"mgr","events":{"1":{"name":"Demo Sailing Club",
 "description":"Club racing every Saturday afternoon on the bay.",
 "admin_password":"admin123","tracker_password":"","timezone":"Australia/Melbourne",
 "home_location":"Melbourne, Australia","home_lat":-37.9965,"home_lon":145.062,
 "archived":false,"enable_signon":true,"finish_recorder":true}}}
JSON
echo "DATA_DIR=$D"
cleanup() { kill $SIM $SPID 2>/dev/null || true; [ -n "$KEEP" ] || rm -rf $D; }
trap cleanup EXIT INT TERM
(cd $D && exec python3 "$R/server/tracker_server.py" --port $PORT --static-dir $D/html \
   --events-file $D/events.json --manager-password mgr --gt06-port $((PORT+1)) \
   --jt808-port $((PORT+2)) --signon-shared-dir $D/shared > server.log 2>&1) & SPID=$!
for i in $(seq 50); do curl -s -o /dev/null http://127.0.0.1:$PORT/api/events && break; sleep 0.2; done
H='-H X-Admin-Password:admin123 -H Content-Type:application/json'
curl -s -X POST $H --data @"$R/scripts/docs/course_slalom.json" "http://127.0.0.1:$PORT/api/event/1/admin/courses/Slalom?create=1" >/dev/null
curl -s -X POST $H --data @"$R/scripts/docs/course_slalom.json" "http://127.0.0.1:$PORT/api/event/1/admin/course" >/dev/null
mkdir -p $D/html/1
( while true; do echo "{\"dir_deg\": 215, \"speed_kn\": 14.2, \"gust_kn\": 18.5, \"obs_ts\": $(date +%s)}" > $D/html/1/wind.json; sleep 30; done ) &
WIND=$!
python3 "$R/server/test_client.py" -H 127.0.0.1 -p $PORT --eid 1 --num-sailors $N --num-support 1 \
   --num-spectators 0 -d 2 --duration 0 > $D/sim.log 2>&1 & SIM=$!
trap 'kill $WIND 2>/dev/null; cleanup' EXIT INT TERM
echo "READY http://127.0.0.1:$PORT/"
wait $SPID
