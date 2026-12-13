import win32file

PIPE_NAME = r"\\.\pipe\bigone_test"

print("Connecting...")

pipe = win32file.CreateFile(
    PIPE_NAME,
    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
    0,
    None,
    win32file.OPEN_EXISTING,
    0,
    None
)

print("Connected!")

_, data = win32file.ReadFile(pipe, 4096)

print("\nReceived from BigOneService:")
print(data.decode())

win32file.CloseHandle(pipe)