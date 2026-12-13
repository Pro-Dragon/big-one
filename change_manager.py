class ChangeManager:

    def __init__(self):
        self.changes = {}

    def add(self, path, event):

        current = self.changes.get(path) 

        if current is None:
            self.changes[path] = event
            return

        if current == "CREATED":
            if event == "DELETED":                  #when we are in the current process the file was created and later it was deleted our engine still haven't find this file and finally it was deleted so what's the point of maintaining it. 
                del self.changes[path]
            return

        if current == "MODIFIED":
            if event == "DELETED":
                self.changes[path] = "DELETED"
            return

        if current == "DELETED":
            return

    def flush(self):
        result = self.changes
        self.changes = {}
        return result

manager = ChangeManager()

manager.add("test.txt", "CREATED")
manager.add("test.txt", "DELETED")
# manager.add("test.txt", "MODIFIED")

print(manager.flush())