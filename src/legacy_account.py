"""Identify the last pre-decimal producer without running archived code."""

from search import PLAN_SHA, compact
from vision import sha

# SHA-256 of the LF blobs in dd7fdeca60f18e9eafb4d3614477f0e762c2a0c3.
# The old summary stores one calculation fingerprint, not its individual inputs.
BASE = {
    "search": "7b0bd418dc798a849e016cbca604806725a7dc794983328307a265283024cc6e",
    "search_checkpoint": "8a4c5a62298196a9e8fcd60c485413c15c7bf63e56621c9365b587f4ee88ebfc",
    "portfolio": "2aa16277b369c6e9d02d9a9029e728f8b1722ba653616b7e0175bc8987210eaf",
    "dataset": "5a5d9cd381f0188a75629d9da375a446f70287c99f669d029d684f5f6c4c2c2a",
    "vision": "c433602eea6fc5e85ed376044388c98232d7142faaf57e9f0e69925eeece56e7",
    "lab": "8da1e3d6ea95f782924e068f77a0138a1b81492c5ab0ef91551d1eeaf67c38d9",
    "lean_sma": "a774d17190546a267f06ea20aab49109e4149b72be31e1b58d9e83977eb85e07",
    "qt_reference": "1c6f3ab0e4649ecf3626509ca0474f69cfa4148c563e9a5b5b7444b4037da039",
    "indicators": "eb0c1f64e85bb32867e191082c3ac32d13e6ad292cabf51b2c4501c6cb5ae1f6",
}
NIGHT = {
    "research": "6ce1eb5ebd42397f0972dcd446f324107a49a535257d90ede15b7e89b6c3cfd1",
    "verify_research": "f5ba0b0fb3f2e956fd2c4f800d7c33991b809cd9d0fc210929117111ee539738",
    "idea_catalog": "b879976a9f8ed9b33f046027e355c0018863c4b2df2dd229bc77003ef7a4f1f7",
    "night_verifier": "577fe09f3f98fd91a3cb77b65b732115086202feeb003f071ca31f767482e948",
}
MODEL = {
    "agents_lab": "63743bd62d4ba399d9914a47e2a7cee6fbfd918448d032ed45c877eee8a09100",
}


def legacy_balances(report):
    """Select one arithmetic for the entire portable series, never per trade."""
    code, previous = BASE.copy(), []
    if report["spec"]["mode"] == "research":
        study = report["research"]
        previous = study.get("previous")
        if (type(study.get("model")) is not bool or not isinstance(previous, list)
                or not all(isinstance(item, str) for item in previous)
                or previous != sorted(set(previous))):
            return False
        code.update(NIGHT)
        if study["model"]:
            code.update(MODEL)
    key = dict(spec=report["spec"], previous=previous, version=report["dataset"],
               protocol=PLAN_SHA, code=code, numpy="2.4.4")
    # Include the supported Python 3.11 patch releases at the transition.
    return any(sha(compact(dict(key, python=f"3.11.{patch}"))) == report.get("fingerprint")
               for patch in range(19))
