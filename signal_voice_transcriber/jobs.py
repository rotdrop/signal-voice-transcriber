"""Persistent store of voice messages awaiting transcription."""

import json
import os
import tempfile

from .config import expand_path


class JobStore:
    def __init__(self, path):
        self.path = expand_path(path)
        self.jobs = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as stream:
                self.jobs = json.load(stream)

    def __contains__(self, key):
        return key in self.jobs

    def __len__(self):
        return len(self.jobs)

    def items(self):
        return list(self.jobs.items())

    def put(self, key, job):
        self.jobs[key] = job
        self.save()

    def remove(self, key):
        if self.jobs.pop(key, None) is not None:
            self.save()

    def save(self):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".jobs-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(self.jobs, stream, indent=1, sort_keys=True)
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise
