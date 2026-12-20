"""Finish Recorder using the sign-on list (Event Settings: Finish Recorder sailors)."""

import time
from datetime import datetime, timedelta, timezone

from conftest import MANAGER_PASSWORD, create_event


def _midday_tz():
    """An Etc/GMT zone where it is about midday now (so a 06:00-18:00 session is open)."""
    off = 12 - datetime.now(timezone.utc).hour        # local = UTC + off
    off = max(-12, min(14, off))
    name = "UTC" if off == 0 else f"Etc/GMT{'-' if off > 0 else '+'}{abs(off)}"
    today = (datetime.now(timezone.utc) + timedelta(hours=off)).date().isoformat()
    return name, today


def _setup_signon(http_client, eid, pw):
    """Three sailors on the list, a session open now; Alice and Bob sign on, Bob signs off."""
    h = {"X-Admin-Password": pw}
    csv = ("Name,Sail Number\r\nAlice Archer,AUS 10\r\nBob Baker,AUS 9\r\n"
           "Carol Cole,NZL 3\r\n")
    status, prev = http_client.post(f"/api/event/{eid}/signon/admin/sailors/import",
                                    data={"csv": csv, "list_name": "Entrants"}, headers=h)
    assert status == 200, prev
    status, body = http_client.post(f"/api/event/{eid}/signon/admin/sailors/import",
                                    data={"csv": csv, "list_name": "Entrants", "commit": True,
                                          "revision": prev["revision"]}, headers=h)
    assert status == 200, body

    _, today = _midday_tz()
    status, sess = http_client.post(f"/api/event/{eid}/signon/admin/sessions/create",
                                    data={"local_date": today, "period": "other", "label": "Race day",
                                          "opens": "06:00", "closes": "18:00", "due": "20:00"},
                                    headers=h)
    assert status == 200, sess
    sid = sess["sid"]

    status, board = http_client.get(f"/api/event/{eid}/signon/admin/s/{sid}/board", headers=h)
    assert status == 200, board
    ids = {s["name"]: s["id"] for s in board["sailors"]}
    assert {"Alice Archer", "Bob Baker", "Carol Cole"} <= set(ids)

    def act(name, action, sail=""):
        st, b = http_client.post(f"/api/event/{eid}/signon/admin/s/{sid}/action",
                                 data={"sailor_id": ids[name], "action": action, "sail_number": sail},
                                 headers=h)
        assert st == 200, b

    act("Alice Archer", "on", "AUS 10")
    act("Bob Baker", "on", "AUS 99")        # on a different board than the list says
    act("Bob Baker", "off")
    return ids


def test_finish_list_setting(http_client):
    """The event admin chooses the Finish Recorder's sailors; bad values are refused."""
    tz, _ = _midday_tz()
    eid = create_event(http_client, name="Finish List Setting", admin_password="flset", timezone=tz)
    h = {"X-Admin-Password": "flset"}

    status, view = http_client.get(f"/api/event/{eid}/admin/settings", headers=h)
    assert status == 200
    assert view["settings"]["finish_list"] == "tracked"

    status, body = http_client.post(f"/api/event/{eid}/admin/settings",
                                    data={"set": {"finish_list": "everyone"}}, headers=h)
    assert status == 400

    status, view = http_client.post(f"/api/event/{eid}/admin/settings",
                                    data={"set": {"finish_list": "signon"}}, headers=h)
    assert status == 200, view
    assert view["settings"]["finish_list"] == "signon"
    assert "finish_list" in view["overridden"]

    _, events = http_client.get("/api/events")
    ev = next(e for e in events["events"] if e["eid"] == eid)
    assert ev["finish_list"] == "signon"

    # the manager can set it too, and it is checked
    mh = {"X-Manager-Password": MANAGER_PASSWORD}
    status, _ = http_client.patch(f"/api/manage/event/{eid}", data={"finish_list": "bogus"}, headers=mh)
    assert status == 400


def test_finish_recorder_with_signon_list(http_client):
    """Sailors who signed on are listed for the Finish Recorder and their results keep their names."""
    tz, _ = _midday_tz()
    pw = "flsignon"
    eid = create_event(http_client, name="Finish Signon", admin_password=pw, timezone=tz,
                       enable_signon=True)
    h = {"X-Admin-Password": pw}
    http_client.post(f"/api/event/{eid}/admin/settings", data={"set": {"finish_list": "signon"}}, headers=h)
    ids = _setup_signon(http_client, eid, pw)

    # admin only
    status, _ = http_client.get(f"/api/event/{eid}/signon/admin/finish",
                                headers={"X-Admin-Password": "wrong", "X-Forwarded-For": "10.30.1.1"})
    assert status == 401

    status, fl = http_client.get(f"/api/event/{eid}/signon/admin/finish", headers=h)
    assert status == 200, fl
    assert fl["session"]["label"] == "Race day"
    got = {s["name"]: s for s in fl["sailors"]}
    assert set(got) == {"Alice Archer", "Bob Baker"}         # Carol never signed on
    assert got["Alice Archer"]["sail_number"] == "AUS 10"
    assert got["Alice Archer"]["state"] == "on"
    assert got["Bob Baker"]["sail_number"] == "AUS 99"       # the sail he signed on with
    assert got["Bob Baker"]["state"] == "off"
    assert all("phone" not in s for s in fl["sailors"])

    # record results the way finish.html does: signon-<id>, with the row's name
    _, race = http_client.post(f"/api/event/{eid}/admin/races", data={"name": "Race 1"}, headers=h)
    rid = race["id"]
    status, _ = http_client.post(f"/api/event/{eid}/admin/races/{rid}/start",
                                 data={"start_ts": time.time() - 600}, headers=h)
    assert status == 200
    alice, bob = "signon-" + ids["Alice Archer"], "signon-" + ids["Bob Baker"]
    status, body = http_client.post(f"/api/event/{eid}/admin/races/{rid}/finish",
                                    data={"sailor_id": alice, "finish_ts": time.time(),
                                          "name": "Alice Archer (AUS 10)"}, headers=h)
    assert status == 200, body
    status, body = http_client.post(f"/api/event/{eid}/admin/races/{rid}/dnf",
                                    data={"sailor_id": bob, "name": "Bob Baker (AUS 99)"}, headers=h)
    assert status == 200, body

    _, races = http_client.get(f"/api/event/{eid}/races")
    fins = {f["sailor_id"]: f for f in races["races"][0]["finishers"]}
    assert fins[alice]["status"] == "finished"
    assert fins[alice]["displayid"] == "Alice Archer (AUS 10)"
    assert fins[bob]["status"] == "dnf"
    assert fins[bob]["displayid"] == "Bob Baker (AUS 99)"

    # undo works on the sign-on IDs
    status, _ = http_client.delete(f"/api/event/{eid}/admin/races/{rid}/finish/{alice}", headers=h)
    assert status == 200


def test_finish_signon_list_no_session(http_client):
    """Before any session has opened the list is empty, not an error."""
    eid = create_event(http_client, name="Finish No Session", admin_password="flnone")
    status, fl = http_client.get(f"/api/event/{eid}/signon/admin/finish",
                                 headers={"X-Admin-Password": "flnone"})
    assert status == 200
    assert fl == {"session": None, "sailors": []}


def test_finish_signon_list_follows_the_board(http_client):
    """Marked ashore, withdrawn or reset drops a sailor; signing back on shows the new sail."""
    tz, _ = _midday_tz()
    pw = "flboard"
    eid = create_event(http_client, name="Finish Board", admin_password=pw, timezone=tz)
    h = {"X-Admin-Password": pw}
    ids = _setup_signon(http_client, eid, pw)
    sid = http_client.get(f"/api/event/{eid}/signon/admin/finish", headers=h)[1]["session"]["sid"]

    def act(name, action, sail=""):
        st, b = http_client.post(f"/api/event/{eid}/signon/admin/s/{sid}/action",
                                 data={"sailor_id": ids[name], "action": action, "sail_number": sail}, headers=h)
        assert st == 200, b

    def listed():
        st, fl = http_client.get(f"/api/event/{eid}/signon/admin/finish", headers=h)
        assert st == 200, fl
        return {s["name"]: s["sail_number"] for s in fl["sailors"]}

    act("Bob Baker", "on", "AUS 77")            # back out on another board
    act("Carol Cole", "on", "NZL 3")
    assert listed() == {"Alice Archer": "AUS 10", "Bob Baker": "AUS 77", "Carol Cole": "NZL 3"}
    act("Carol Cole", "ashore")
    act("Alice Archer", "withdrawn")
    assert listed() == {"Bob Baker": "AUS 77"}
    act("Bob Baker", "none")                    # sign-on reset by the race office
    assert listed() == {}


def test_finish_name_and_overrides(http_client):
    """The page's name is used for DNS too, an admin's name for the ID wins, and it is bounded."""
    pw = "flnames"
    eid = create_event(http_client, name="Finish Names", admin_password=pw)
    h = {"X-Admin-Password": pw}
    _, race = http_client.post(f"/api/event/{eid}/admin/races", data={"name": "R"}, headers=h)
    rid = race["id"]
    http_client.post(f"/api/event/{eid}/admin/races/{rid}/start", data={}, headers=h)

    status, _ = http_client.post(f"/api/event/{eid}/admin/user/S01", data={"name": "Admin Name"}, headers=h)
    assert status == 200
    long_name = "N" * 100 + " (AUS 12345678901234567)"
    http_client.post(f"/api/event/{eid}/admin/races/{rid}/dns",
                     data={"sailor_id": "signon-x1", "name": "Dee Ess (AUS 5)"}, headers=h)
    http_client.post(f"/api/event/{eid}/admin/races/{rid}/finish",
                     data={"sailor_id": "S01", "finish_ts": time.time(), "name": "Page Name"}, headers=h)
    http_client.post(f"/api/event/{eid}/admin/races/{rid}/finish",
                     data={"sailor_id": "signon-x2", "finish_ts": time.time(), "name": long_name}, headers=h)
    http_client.post(f"/api/event/{eid}/admin/races/{rid}/finish",
                     data={"sailor_id": "S02", "finish_ts": time.time(), "name": "   "}, headers=h)
    _, races = http_client.get(f"/api/event/{eid}/races")
    fins = {f["sailor_id"]: f for f in races["races"][0]["finishers"]}
    assert fins["signon-x1"]["status"] == "dns" and fins["signon-x1"]["displayid"] == "Dee Ess (AUS 5)"
    assert fins["S01"]["displayid"] == "Admin Name"
    assert fins["signon-x2"]["displayid"] == long_name          # the sail isn't cut off
    assert "displayid" not in fins["S02"]
