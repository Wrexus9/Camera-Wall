"""Store opted-in camera passwords in the current user's Windows Credential Manager."""

import json

try:
    import win32cred
    from pywintypes import error as WindowsCredentialError
except ImportError:
    win32cred = None

NOT_FOUND = 1168


class CredentialStore:
    @classmethod
    def open(cls):
        return cls() if win32cred is not None else None

    def read(self, camera_id):
        try:
            data = win32cred.CredRead(f"Camera Wall/{camera_id}", win32cred.CRED_TYPE_GENERIC)
        except WindowsCredentialError as error:
            if error.winerror == NOT_FOUND:
                return None
            raise OSError("Could not read the Windows credential.") from error
        blob = data["CredentialBlob"]
        # CredWrite accepts text and CredRead returns its UTF-16LE bytes.
        # Older Camera Wall versions attempted to write UTF-8 JSON bytes.
        encoding = "utf-16-le" if blob.startswith(b"[\x00") else "utf-8"
        return data["UserName"], blob.decode(encoding, errors="replace")

    def write(self, camera_id, credential):
        target = f"Camera Wall/{camera_id}"
        if credential is None:
            try:
                win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC)
            except WindowsCredentialError as error:
                if error.winerror != NOT_FOUND:
                    raise OSError("Could not delete the Windows credential.") from error
            return
        username, blob = credential
        try:
            win32cred.CredWrite({
                "Type": win32cred.CRED_TYPE_GENERIC,
                "TargetName": target,
                "UserName": username,
                "CredentialBlob": blob,
                "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
            }, 0)
        except (WindowsCredentialError, TypeError, ValueError) as error:
            raise OSError("Could not save the Windows credential.") from error
        if self.read(camera_id) != credential:
            raise OSError("Windows did not return the saved camera credential.")

    @staticmethod
    def for_camera(camera, password):
        blob = json.dumps([camera.kind, camera.address, password], ensure_ascii=False)
        return camera.username, blob

    def password_for(self, camera):
        stored = self.read(camera.id)
        if stored is None or stored[0] != camera.username:
            return None
        kind, address, password = json.loads(stored[1])
        if kind == camera.kind and address == camera.address and isinstance(password, str):
            return password or None
        return None
