# Running OVCM in Docker (Linux)

OVCM has no native Linux installer yet. Docker is the supported way to run it on Linux, and on any
machine that has Docker. The image is Debian with Python 3.14 and OVCM installed; it runs as an
unprivileged user and keeps everything in two volumes (`/data` for the node's home, `/shared` for
invite files).

## Try it in two minutes: a master and two workers

```
git clone https://github.com/onedotlinks/ovcm && cd ovcm
docker compose up -d --build
docker compose exec master ovcm nodes
docker compose exec master ovcm submit --manifest /app/examples/batch.json --wait 240
docker compose down -v                 # remove everything when you are done
```

The compose file starts a master and two workers on a private network. The master writes one invite
per worker into the shared volume, and each worker enrols with it. `worker1` lends 1 CPU slot and
512 MiB, `worker2` lends 3 slots and 2048 MiB, so the 24 example jobs split about 1 to 3. Change the
numbers under `environment:` in `docker-compose.yml`.

The compose file sets `OVCM_START_STAGGER_S: "0"` so the workers start jobs together. Without it a
worker starts at most one job a minute, which is gentler on a machine someone is using but slow for
a demo.

Restarting the containers (`docker compose restart`) is safe: the nodes keep their identity in the
volumes.

## Run a self-test from the image

```
docker build -t ovcm .
docker run --rm ovcm selftest
```

## Use real machines

The compose file is for trying OVCM out on one computer. To pool real machines, run the master and
each worker on their own machine and give the containers the machine's network:

```
# master machine
docker run --rm -v ovcm-master:/data ovcm init --role master --name master --advertise <LAN-IP>
docker run -d --name ovcm-master --network host -v ovcm-master:/data ovcm start
docker exec ovcm-master ovcm invite --out /data/invite.json
docker cp ovcm-master:/data/invite.json .      # carry it to the worker, e.g. by USB stick

# each worker machine
docker run --rm -v ovcm-worker:/data ovcm init --role worker --name laptop1 \
  --master https://<MASTER-LAN-IP>:8443 --cpu-slots 2 --memory-mib 2048
docker run --rm -v ovcm-worker:/data -v "$PWD":/in ovcm join --invite-file /in/invite.json
docker run -d --name ovcm-worker --network host -v ovcm-worker:/data ovcm start
```

`--network host` works on Linux hosts only. **We have not tested this multi-machine setup;** we
tested the compose file above. Report what you find.

## Limits

* A worker in a container sees the container's memory and CPU limits, not the whole machine, and
  runs jobs inside the container. Give it a `--memory` and `--cpus` that match what it lends.
* Start-at-sign-in is not relevant in Docker: use `--restart unless-stopped`.
* The disk pool and project runs that need `node` or `git` are not covered: the image has neither.
