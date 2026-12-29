"""Directory aliases for local bundle tests on POSIX and Windows."""

import sys


def directory_alias(link, directory):
    if sys.platform == "win32":
        # Directory junctions work without the symbolic-link privilege.
        from _winapi import CreateJunction
        CreateJunction(str(directory.resolve()), str(link))
    else:
        link.symlink_to(directory, target_is_directory=True)
    return link
