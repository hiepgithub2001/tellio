class Context:
    """What a handler gets besides its job: a way to save progress after each step."""

    def __init__(self, store, job):
        self.store, self.job = store, job

    def save(self, **progress):
        """Merge into the checkpoint; a None value removes that key."""
        for key, value in progress.items():
            if value is None:
                self.job.checkpoint.pop(key, None)
            else:
                self.job.checkpoint[key] = value
        self.store.save_checkpoint(self.job.id, self.job.checkpoint)

    def log(self, message):
        print(f"[job {self.job.id}] {message}", flush=True)
