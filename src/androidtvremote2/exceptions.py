"""Exceptions."""


class CannotConnect(Exception):
    """Error to indicate we cannot connect."""


class ConnectionClosed(Exception):
    """Error to indicate a regular EOF was received or the connection was aborted or closed."""


class InvalidAuth(Exception):
    """Error to indicate there is invalid auth."""


class VoiceSessionInProgress(Exception):
    """Error to indicate a voice session is already in progress."""


class PushToTalkNotEnabled(Exception):
    """Error to indicate push-to-talk is not enabled: not requested by the client or not offered by the device."""
