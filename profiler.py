import os
import time
import psutil


class Profiler:
    def __init__(self):
        self.process = psutil.Process(os.getpid())
        self.start_time = time.perf_counter()

    def memory_mb(self):
        return self.process.memory_info().rss / (1024 * 1024)

    def checkpoint(self, name):
        elapsed = time.perf_counter() - self.start_time
        memory = self.memory_mb()

        print(
            f"{name:<25} "
            f"Time: {elapsed:>8.3f} s | "
            f"RAM: {memory:>8.2f} MB"
        )

    def finish(self):
        elapsed = time.perf_counter() - self.start_time
        memory = self.memory_mb()

        print("\n" + "=" * 60)
        print(f"Execution Time : {elapsed:.3f} s")
        print(f"RAM Usage      : {memory:.2f} MB")
        print("=" * 60)