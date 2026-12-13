from pathlib import Path


ROOT = Path(r"C:\Users").resolve()

def is_in_root(path):
    try:
        Path(path).resolve().relative_to(ROOT)
        return True
    except ValueError:
        return False

print(is_in_root(r"C:\Users\Dhanush\Documents\Test.txt"))
print(is_in_root(r"C:\Windows\System32\abc.dll"))
print(is_in_root(r"C:\Program Files\Git\bin\git.exe"))