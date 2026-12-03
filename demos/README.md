# Demos

Terminal demos of Jaime. Each demo lives in its own folder under `demos/` and
walks a real Juju model through one incident, recording the session with
asciinema. Only the resulting GIF is published - it is shown on the matching
page under `docs/tutorials/examples/`.

A demo folder contains:

    README.md      what to set up before recording
    prestage.sh    checks that setup; changes nothing
    demo.sh        the demo itself
    demo-byobu.sh  records demo.sh in a split screen
    demo.cast      the recording

The setup a demo needs is described in its own `README.md`.

## Install the tools

The demos need `juju`, `asciinema`, `agg`, `ffmpeg`, `byobu` (with `tmux`) and
`jq`. Install `asciinema` and `agg` with:

    sudo apt install asciinema

    curl -Lo agg https://github.com/asciinema/agg/releases/latest/download/agg-x86_64-unknown-linux-gnu
    chmod +x agg
    sudo mv agg /usr/local/bin/

## Record

From the demo's own folder:

    cd demos/<name>
    ./prestage.sh      # checks the setup
    ./demo-byobu.sh    # records a split screen into demo.cast.YYMMDDHHMM

The recording starts by itself. Press `F6` (or the tmux prefix then `d`) to
stop. To record on a single pane instead:

    asciinema rec demo.cast --idle-time-limit 2 -c ./demo.sh

## Publish the recording

1. Remove anything private. The `.cast` is plain text, so check it for secret
   URIs, IP addresses, hostnames or your login:

       grep -aoE 'secret:[a-z0-9]+|[0-9]{1,3}(\.[0-9]{1,3}){3}' demo.cast

2. Render a GIF:

       agg --speed 2 --font-size 14 --idle-time-limit 1 demo.cast demo.gif

3. Copy the GIF onto the matching page:

       cp demo.gif ../docs/tutorials/examples/<name>/demo.gif

For slides, the GIF can be turned into an MP4:

    ffmpeg -i demo.gif -movflags faststart -pix_fmt yuv420p \
      -vf "scale=trunc(iw/2)*2:trunc(ih/2)*2" demo.mp4

## Replay

    asciinema play demo.cast     # add -s 2 to double the speed

## Making a new demo

To add a demo, write a demo walkthrough script for your scenario. The `demo.sh`
and `demo-byobu.sh` scripts in the existing demo folder are good examples to
follow.
