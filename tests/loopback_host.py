"""Profile checks for the temporary Windows model and queue workers."""

import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import shutil

import model_windows as model


def exempt(sid):
    # Read-only NetworkIsolationGetAppContainerConfig. Compare only the SID
    # allocated for this call and never return or print any other identities.
    class Entry(c.Structure):
        _fields_ = [("sid", c.c_void_p), ("attributes", w.DWORD)]

    entries = c.POINTER(Entry)()
    count = w.DWORD()
    api, ptr = model.api, c.c_void_p
    query = api(c.WinDLL("FirewallAPI.dll"), "NetworkIsolationGetAppContainerConfig",
                w.DWORD, c.POINTER(w.DWORD), c.POINTER(c.POINTER(Entry)))
    equal = api(model.advapi, "EqualSid", w.BOOL, ptr, ptr)
    heap = api(model.kernel, "GetProcessHeap", ptr)()
    free = api(model.kernel, "HeapFree", w.BOOL, ptr, w.DWORD, ptr)
    status = query(c.byref(count), c.byref(entries))
    if status:
        raise c.WinError(status)
    if not entries:
        if count.value:
            raise ValueError("Missing SID list")
        return False
    try:
        return any(equal(sid, entries[i].sid) for i in range(count.value))
    finally:
        for i in range(count.value):
            free(heap, 0, entries[i].sid)
        free(heap, 0, entries)


def check_profile(sid, profiles):
    name = w.LPWSTR()
    model.check(model.sid_text(sid, c.byref(name)))
    try:
        if name.value in profiles:
            raise ValueError("Reused profile")
        profiles.add(name.value)
    finally:
        model.free(name)
    return exempt(sid)


def observe_queue(log):
    from loopback_probe import QueueFeed

    original = model.launch
    profiles = set()

    def observe(folder, sid, source, *, feed, **kwargs):
        shutil.copyfile(Path(__file__).with_name("loopback_model.py"), folder / "loopback_model.py")
        flag = check_profile(sid, profiles)
        probe = QueueFeed(feed)
        result = original(folder, sid, source, feed=probe, **kwargs)
        with open(log, "a", encoding="ascii") as output:
            print(json.dumps([flag, probe.observation()]), file=output)
        return result

    model.launch = observe


if __name__ == "__main__":
    if not os.environ.get("STRATEGYLAB_MODEL_PIPE"):
        raise ValueError("Missing .NET model host")
    original = model.launch
    checks = []
    profiles = set()

    def observe(folder, sid, source):
        checks.append(check_profile(sid, profiles))
        return original(folder, sid, source)

    model.launch = observe
    row = dict(id="synthetic", family="sma", symbol="ETH/USDT", period=10,
               edge=0., stress=0., late=0., dd=0., holdDD=0., cycles=0, net=0.)
    proposal = model.propose([], [], 1, 3)
    critique = model.critique(row, [0.], 1)
    print(json.dumps(dict(exempt=checks, proposal=proposal, critique=critique)))
