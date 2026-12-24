"""skills/chief-of-staff/scripts/tomli/ is the unmodified tomli 2.0.1 package, with its license.

placement.py uses it only where the standard library has no tomllib (Python before 3.11). The hashes are those in the
RECORD file of tomli-2.0.1-py3-none-any.whl from PyPI, whose SHA-256 is
939de3e7a6161af0c887ef91b7d41a53e7c5a1ca976325f429cb46ea9bc30ecc. A new version replaces every line of PINNED.
"""

import hashlib
import unittest

from tests import REPO_ROOT

TOMLI = REPO_ROOT / "skills/chief-of-staff/scripts/tomli"
PINNED = {
    "LICENSE": "b80816b0d530b8accb4c2211783790984a6e3b61922c2b5ee92f3372ab2742fe",
    "__init__.py": "26153057ae830758381efb7551009531d7c2bbe220015f055e6bc353da27c5de",
    "_parser.py": "83df8435a00b4be07c768918a42bb35056a55a5a20ed3f922183232d9496aed3",
    "_re.py": "75b8e0e428594f6dca6bdcfd0c73977ddb52a4fc147dd80c5e78fc34ea25cbec",
    "_types.py": "f864c6d9552a929c7032ace654ee05ef26ca75d21b027b801d77e65907138b74",
    "py.typed": "f0f8f2675695a10a5156fb7bd66bafbaae6a13e8d315990af862c792175e6e67",
}


class TomliVendorTest(unittest.TestCase):
    def test_the_copy_is_the_released_package(self):
        found = {path.relative_to(TOMLI).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in TOMLI.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
        self.assertEqual(found, PINNED)


if __name__ == "__main__":
    unittest.main()
