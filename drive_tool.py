"""
title: Direct Drive Access
author: chatui
version: 0.1.0
description: Lets the assistant list, read, and write files in Google Drive via an already-authenticated rclone remote.
"""

import asyncio
import os
import tempfile


REMOTE = "gdrive:"
TIMEOUT = 30
MAX_CHARS = 50000


async def _run(args: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "", f"rclone command timed out after {TIMEOUT}s"
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


class Tools:
    """Direct Google Drive access via an already-authenticated rclone remote.

    No OAuth flow needed here -- this reuses the same 'gdrive' rclone remote
    already authenticated and used elsewhere on this droplet. Three
    operations: list files, read a file's text content, and write/upload a
    file.
    """

    async def list_files(self, folder: str = "") -> str:
        """List files in a Google Drive folder.

        :param folder: Path within Drive to list (e.g. 'bridge' or
            'bridge/archive'). Leave empty to list the Drive root.
        """
        path = f"{REMOTE}{folder}"
        code, out, err = await _run(["rclone", "lsf", path])
        if code != 0:
            return f"Failed to list '{folder or '(root)'}': {err.strip() or 'unknown error'}"
        if not out.strip():
            return f"No files found in '{folder or '(root)'}'."
        return out

    async def read_file(self, path: str) -> str:
        """Read a file's text content from Google Drive.

        :param path: Full path within Drive to the file (e.g.
            'bridge/notes.txt'). Only works well for text-based files.
        """
        code, out, err = await _run(["rclone", "cat", f"{REMOTE}{path}"])
        if code != 0:
            return f"Failed to read '{path}': {err.strip() or 'unknown error'}"
        if len(out) > MAX_CHARS:
            return out[:MAX_CHARS] + f"\n\n[...truncated, file is longer than {MAX_CHARS} chars]"
        return out

    async def write_file(self, path: str, content: str) -> str:
        """Write/upload a text file to Google Drive.

        :param path: Full destination path within Drive, including filename
            (e.g. 'bridge/output.txt').
        :param content: The full text content to write to that file.
        """
        filename = os.path.basename(path) or "upload.txt"
        dest_folder = os.path.dirname(path)
        with tempfile.TemporaryDirectory() as tmpdir:
            local_path = os.path.join(tmpdir, filename)
            with open(local_path, "w", encoding="utf-8") as f:
                f.write(content)
            dest = f"{REMOTE}{dest_folder}" if dest_folder else REMOTE
            code, out, err = await _run(["rclone", "copy", local_path, dest])
        if code != 0:
            return f"Failed to write '{path}': {err.strip() or 'unknown error'}"
        return f"Wrote '{path}' to Google Drive successfully."
