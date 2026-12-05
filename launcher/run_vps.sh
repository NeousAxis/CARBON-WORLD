#!/bin/bash
set -e
cd "$HOME/CARBON-WORLD"
source venv/bin/activate
mkdir -p logs
TS=$(date +%Y%m%d_%H%M%S)
exec >> "logs/cron_$TS.log" 2>&1
echo "=== Run started at $(date -Iseconds) ==="

# Lockfile: skip if a previous run is still active (prevents pileup under quota backpressure)
LOCKFILE="/tmp/carbon-worker.lock"
exec 200>"$LOCKFILE"
if ! flock -n 200; then
  echo "=== SKIP: previous run still active, exiting cleanly at $(date -Iseconds) ==="
  exit 0
fi

BEFORE=$(git rev-parse HEAD)

# Pull latest code
git fetch origin main --quiet || true
git reset --hard origin/main --quiet

AFTER=$(git rev-parse HEAD)

# Rebuild the frontend when web/ (or the RSS source list) differs from the
# commit the live site was last built from, not merely from the previous HEAD.
# On 2026-12-05 the 19:00 build failed (ENOTEMPTY: the running server writes
# ISR pages into .next while the build cleans it); the next runs saw no web/
# diff between their own BEFORE and AFTER, so the change never went live, and
# set -e had also killed that run's pipeline. Now a failed build is retried
# once in place, the run goes on to the pipeline, and the next run retries.
BUILT_FILE="data/web_built_commit"
BUILT=$(cat "$BUILT_FILE" 2>/dev/null || true)
if [ -z "$BUILT" ] || ! git cat-file -e "$BUILT^{commit}" 2>/dev/null; then
  BUILT="$BEFORE"
fi
# Persist the base before building, so a failed build still leaves the next
# run something to compare against
echo "$BUILT" > "$BUILT_FILE"

build_web() {
  python3 scripts/export_sources.py || return 1
  (
    cd web || exit 1
    npm install --no-audit --no-fund --silent || exit 1
    npm run build && exit 0
    echo "=== Next.js build failed, retrying once at $(date -Iseconds) ==="
    npm run build
  )
}

if [ "$BUILT" != "$AFTER" ]; then
  CHANGED=$(git diff --name-only "$BUILT" "$AFTER" -- "web/" ":(exclude)web/data/" "worker/rss_fetcher.py" | head -1)
  if [ -n "$CHANGED" ]; then
    echo "Frontend or RSS source list changed since the live build ($BUILT), regenerating sources.json and rebuilding Next.js..."
    if build_web && sudo -n systemctl restart carbon-web; then
      echo "$AFTER" > "$BUILT_FILE"
      echo "carbon-web restarted"
    else
      echo "=== WARNING: frontend build or restart failed at $(date -Iseconds), the site keeps the previous build; the next run retries ==="
    fi
  else
    echo "Only data/non-frontend changes, skipping rebuild"
    echo "$AFTER" > "$BUILT_FILE"
  fi
fi

# Run pipeline — hard wall-clock cap so a hung network call can never hold
# the flock forever. On 2026-05-18 a feedparser fetch with no socket timeout
# froze the run for 4 days; every subsequent cron SKIP'd on the held lock and
# the dashboard went stale. 25 min < the 30 min cron interval, and a healthy
# run is ~3-15 min, so this only fires on a genuine hang.
if ! timeout --signal=KILL 1500 python3 worker/main.py; then
  echo "=== WARNING: pipeline timed out (>25 min) or exited non-zero at $(date -Iseconds) ==="
fi

# French decision brief on each pending /review item (worker/review_brief.py,
# 2026-12-05). Its own step, after the pipeline whatever its exit path, so a
# provider outage only leaves the briefs missing and never blocks the push.
if ! timeout --signal=KILL 600 python3 worker/review_brief.py; then
  echo "=== WARNING: review briefs failed or timed out at $(date -Iseconds) ==="
fi

# Commit and push updated exports if changed
if git diff --quiet -- data/export.json web/data/export.json web/data/review_queue.json; then
  echo "No data changes to push"
else
  git add data/export.json web/data/export.json web/data/review_queue.json 2>/dev/null || true
  git commit -m "chore: auto-update export.json from VPS pipeline run" --quiet
  git push origin main --quiet && echo "Pushed export to GitHub"
fi

# Cleanup old logs (keep last 20)
ls -t logs/cron_*.log 2>/dev/null | tail -n +21 | xargs -r rm -f

echo "=== Run ended at $(date -Iseconds) ==="
