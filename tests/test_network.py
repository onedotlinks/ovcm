"""Home/office networks: the master follows its addresses, workers fail over and learn them.

Simulated on one machine: "another network's address" is an IP this machine does
not have (10.255.0.9); "joining that network" is adding 127.0.0.1 to the list.
"""

import pytest

from conftest import MasterHandle, WorkerHandle, cpu_manifest, free_port, wait_for
from ovcm.cli import split_urls
from ovcm.config import WorkerConfig
from ovcm.master.server import issue_server_certificate, listen_targets

ELSEWHERE = "10.255.0.9"  # an address on "the other network": not on this machine


def set_advertise(master: MasterHandle, addrs: list[str], labels: dict | None = None) -> None:
    """What `ovcm network add/remove` does: update config and re-issue the certificate."""
    cfg = master.home.load()
    cfg.master.advertise = addrs
    cfg.master.labels = labels or {}
    issue_server_certificate(master.home, addrs)
    master.home.save(cfg)


def test_unit_helpers():
    assert split_urls(["https://a:1,https://b:2/", "https://a:1"]) == ["https://a:1", "https://b:2"]
    with pytest.raises(SystemExit):
        split_urls(["http://plain:80"])
    w = WorkerConfig(master_url="https://b:1", master_urls=["https://a:1", "https://b:1"],
                     data_dir="x", cpu_slots=1, memory_mib=1024)
    assert w.all_urls() == ["https://b:1", "https://a:1"]
    from ovcm.config import MasterConfig

    m = MasterConfig(advertise=["192.168.1.10", "192.168.2.10", "master.local"], data_dir="x")
    assert listen_targets(m, {"192.168.2.10", "127.0.0.1"}) == ["192.168.2.10"]
    assert listen_targets(m, {"127.0.0.1"}) == []


def test_master_follows_network_changes_without_restart(tmp_path):
    # The master starts while away from every network it knows: it must still come up
    # (dashboard/CLI usable) with no worker listener.
    master = MasterHandle(tmp_path, advertise=[ELSEWHERE])
    master.start()
    try:
        net = master.admin.get("/admin/v1/network").json()
        assert net["listening"] == [] and net["present"] == []
        # "Arrive" on the network: the address list now includes one this machine has.
        set_advertise(master, [ELSEWHERE, "127.0.0.1"], {ELSEWHERE: "home", "127.0.0.1": "office"})
        wait_for(lambda: master.admin.get("/admin/v1/network").json()["listening"] == ["127.0.0.1"],
                 timeout=10, msg="listener on the new network")
        w = WorkerHandle(tmp_path, master, "laptop1")
        w.join()
        w.start()
        try:
            assert master.wait_job(master.submit(cpu_manifest()))["status"] == "succeeded"
        finally:
            w.stop()
        # "Leave" the network: its listener closes.
        set_advertise(master, [ELSEWHERE])
        wait_for(lambda: master.admin.get("/admin/v1/network").json()["listening"] == [],
                 timeout=10, msg="listener closed")
    finally:
        master.shutdown()


def test_worker_fails_over_to_the_reachable_address(master, tmp_path):
    dead = f"https://127.0.0.1:{free_port()}"  # nothing listens here: "the home address, seen from the office"
    w = WorkerHandle(tmp_path, master, "laptop1")
    cfg = w.home.load()
    cfg.worker.master_url, cfg.worker.master_urls = dead, [dead, master.url]
    w.home.save(cfg)
    w.join()  # join skips the unreachable address
    assert w.home.load().worker.master_url == master.url
    # Start with the dead address first again: the agent must fail over by itself.
    cfg = w.home.load()
    cfg.worker.master_url, cfg.worker.master_urls = dead, [dead, master.url]
    w.home.save(cfg)
    w.start()
    try:
        assert master.wait_job(master.submit(cpu_manifest()))["status"] == "succeeded"
        assert w.home.load().worker.master_url == master.url  # remembered for next time
    finally:
        w.stop()


def test_worker_learns_new_master_address_from_heartbeat(master, make_worker):
    w = make_worker("laptop1")
    office = f"https://{ELSEWHERE}:{master.cfg.master.port}"
    assert office not in w.home.load().worker.all_urls()
    set_advertise(master, ["127.0.0.1", ELSEWHERE], {ELSEWHERE: "office"})
    wait_for(lambda: office in w.home.load().worker.all_urls(), timeout=10, msg="worker learned office address")
    # Still connected through the address that works.
    assert w.home.load().worker.master_url == master.url


def test_pick_preferred_uses_the_first_address_that_answers():
    from ovcm.agent.agent import pick_preferred

    cable, wifi = "https://192.168.77.1:8443", "https://192.168.1.10:8443"
    order = [cable, wifi]
    tried = []

    def up(*alive):
        def answers(u):
            tried.append(u)
            return u in alive
        return answers

    assert pick_preferred(wifi, order, up(cable, wifi)) == cable      # cable answers: use it
    assert pick_preferred(wifi, order, up(wifi)) == wifi              # cable unplugged: stay on Wi-Fi
    tried.clear()
    assert pick_preferred(cable, order, up(cable, wifi)) == cable     # already preferred: nothing tried
    assert tried == []
    assert pick_preferred(wifi, [], up(cable)) == wifi                # master sent no order: keep
    old = "https://192.168.1.9:8443"                                     # no longer listed: ranks last
    assert pick_preferred(old, order, up(wifi)) == wifi


def test_worker_returns_to_the_preferred_address_by_itself(master, tmp_path):
    from ovcm.agent.agent import Agent

    cable = f"https://{ELSEWHERE}:{master.cfg.master.port}"  # preferred, but not answering here yet
    w = WorkerHandle(tmp_path, master, "laptop2")
    w.join()
    cfg = w.home.load()
    cfg.worker.master_url, cfg.worker.master_urls = master.url, [master.url, cable]
    cfg.worker.preferred_urls = [cable, master.url]
    w.home.save(cfg)
    a = Agent(w.home)
    try:
        a._prefer_first()                      # real probe: the cable does not answer -> stay
        assert a.current_url == master.url
        a._answers = lambda u: True             # "cable plugged back in"
        a._prefer_first()
        assert a.current_url == cable and str(a.client.base_url).rstrip("/") == cable
        assert w.home.load().worker.master_url == cable
    finally:
        a.client.close()


def test_a_running_worker_follows_the_masters_preference(master, tmp_path):
    from ovcm.cli import main as cli_main

    cable = f"https://{ELSEWHERE}:{master.cfg.master.port}"
    w = WorkerHandle(tmp_path, master, "laptop2")
    w.join()
    cfg = w.home.load()
    cfg.worker.prefer_check_s = 1.0
    w.home.save(cfg)
    w.start()
    try:
        wait_for(lambda: w.agent.connected, timeout=10, msg="connected")
        # `ovcm network add <ip> --label cable --first` on the master: the cable goes first.
        cli_main(["--home", str(master.home.root), "network", "add", ELSEWHERE, "--label", "cable", "--first"])
        assert master.home.load().master.advertise[0] == ELSEWHERE
        wait_for(lambda: w.agent.preferred[:1] == [cable], timeout=10, msg="worker learned the preference")
        assert w.home.load().worker.preferred_urls[0] == cable
        assert w.agent.current_url == master.url  # the cable does not answer here: stays put
        w.agent._answers = lambda u: True         # it answers now
        wait_for(lambda: w.agent.current_url == cable, timeout=10, msg="moved to the preferred address")
    finally:
        w.stop()
