import win32serviceutil
import win32service
import win32event
import servicemanager


class BigOneService(win32serviceutil.ServiceFramework):

    _svc_name_ = "BigOneService"
    _svc_display_name_ = "Big-one Service"
    _svc_description_ = "Privileged filesystem change monitoring service for Big-one."

    def __init__(self, args):
        super().__init__(args)

        self.stop_event = win32event.CreateEvent(
            None,
            0,
            0,
            None
        )

    def SvcStop(self):
        self.ReportServiceStatus(
            win32service.SERVICE_STOP_PENDING
        )

        win32event.SetEvent(self.stop_event)

    def SvcDoRun(self):
        servicemanager.LogInfoMsg(
            "BigOneService started."
        )

        win32event.WaitForSingleObject(
            self.stop_event,
            win32event.INFINITE
        )

        servicemanager.LogInfoMsg(
            "BigOneService stopped."
        )


if __name__ == "__main__":
    win32serviceutil.HandleCommandLine(
        BigOneService
    )