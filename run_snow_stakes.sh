#!/bin/bash
# Download snow stake camera images, then read and plot them.
# Run from cron every 15 minutes.
cd /home/ron/snow_stake_reader || exit 1
UV=/home/ron/.local/bin/uv

# Skip this run if the previous one is still going
exec 9>/tmp/snow_stake_reader.lock
flock -n 9 || { echo "$(date) previous run still active, skipping"; exit 0; }

echo "=== $(date) ==="
$UV run python src/image_download.py || echo "image_download failed (exit $?)"
$UV run python src/read_plot_snowstakes.py -t /home/www/html/ron/snow_stake_reading/output/ \
    || echo "read_plot_snowstakes failed for at least one camera (exit $?)"
