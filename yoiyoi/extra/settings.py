"""Settings module"""

import os
import uuid
from datetime import datetime
from pathlib import Path

from pydantic import AnyUrl, BaseModel, Field, SecretStr
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

# current timestamp & app directory
DATE_RUN = datetime.now()
WORK_DIR = Path(os.getcwd())
UUID_RUN = uuid.uuid4().hex[:6].upper()


class BotSettings(BaseSettings):
    ##### main #####

    # telegram tokens
    api_id: int = Field(0)
    api_hash: str = Field("")
    token: str = Field("")

    local_server: str = Field("")

    # postesql database URL
    database_url: str = Field("sqlite:///./db.sqlite3")

    # xiaohongshu api
    xhs_api_url: str | None = Field("http://xhs-downloader:5556/xhs/detail")

    # twitter [auth_token] (needed for gallery-dl's twitter API)
    tw_token: str | None = Field("")

    # twitter [ct0] (needed for gallery-dl's twitter API)
    tw_cookie: str | None = Field("")

    # twitter [username] (needed for gallery-dl's twitter API)
    tw_user: str | None = Field("")

    # twitter [password] (needed for gallery-dl's twitter API)
    tw_pass: str | None = Field("")

    # deprecated! instagram [sessionid] (needed for gallery-dl's instagram API)
    ig_token: str | None = Field("")

    # youtube cookies (needed for yt-dlp's youtube API)
    yt_cookies: str | None = Field("")

    # tiktok cookies (needed for yt-dlp's tiktok API)
    tt_cookies: str | None = Field("")

    # xiaohongshu cookies
    xhs_cookie: str | None = Field("")

    # secret cookies key (see above)
    secret_key: SecretStr | None = Field(None)

    # pixiv refresh token (needed for pixiv API)
    px_refresh: str | None = Field("")

    # telegram channel id [in the form -100XXXXXXXXXX] used as a dump for inline mode
    dump: int = Field(0)

    ##### webserver #####

    api_key: str = Field("0" * 32, min_length=32)

    ##### webhook #####

    # host name
    hook_url: str | None = Field("")

    # public port
    port: int = Field(88)

    # private port
    private_port: int = Field(8888)

    ##### bot files #####

    # cache directory
    cache_dir: Path = Field(WORK_DIR / "cache")

    # help file
    help_file: Path = Field(WORK_DIR / "help.txt")

    # advanced help file
    help_advanced_file: Path = Field(WORK_DIR / "help_advanced.txt")

    # settings file
    log_settings_file: Path = Field(WORK_DIR / "settings.toml")

    ##### optional #####

    # whether to use local image resizer (memory should not be limited)
    resizer_local: bool | None = Field(True)

    # whether to use local converter (memory should not be limited)
    converter_local: bool | None = Field(True)

    # image resizer API to send requests to, if memory is limited
    resizer_api: str | None = Field("")

    # converter API to send requests to, if memory is limited
    converter_api: str | None = Field("")

    # logtail token
    logtail_token: str | None = Field("")

    # google cloud logging
    gd_log: str | None = Field("")

    # health check URL
    health_check_url: AnyUrl | None = None

    # use proxy getter manager?
    proxy_disabled: bool | None = Field(True)

    # your proxy URL
    proxy_url: AnyUrl | None = None

    # pot provider
    pot_provider: str | None = None

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        secrets_dir="/run/secrets",
        secrets_dir_missing="ok",
    )


bot_settings = BotSettings()


class FileLog(BaseModel):
    enable: bool = Field(False)
    date: str = Field("%Y-%m-%d.%H-%M-%S")
    path: Path = Field(WORK_DIR / "log")
    pref: str = Field("")


class BasicLog(BaseModel):
    level: str = Field("DEBUG")
    form: str = Field("%(asctime)s [%(levelname)s] > %(name)s: %(message)s")


class OutLog(BasicLog):
    file: BasicLog | None


class ExcludeLog(BasicLog):
    name: str
    enable: bool = Field(False)
    level: str = Field("WARNING")


class LogSettings(BaseSettings):
    file: FileLog
    root: OutLog
    bot: OutLog
    tail: OutLog

    lib: list[ExcludeLog]

    model_config: SettingsConfigDict = SettingsConfigDict(
        toml_file=bot_settings.log_settings_file
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        **kwargs,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (TomlConfigSettingsSource(settings_cls),)


log_settings = LogSettings()
