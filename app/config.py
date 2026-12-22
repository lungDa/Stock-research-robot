import os, json
from dataclasses import dataclass
from dotenv import load_dotenv
load_dotenv()


def main_only_secrets(env=os.environ):
    """Drop production secrets from a GitHub Actions run that is not exactly on main.

    GitHub compares expression strings case-insensitively, so the workflows' own
    `github.ref == 'refs/heads/main'` also lets a branch named "Main" through. Jobs that get
    production secrets set PRODUCTION_DB_REQUIRED (or MAIN_ONLY_SECRETS); here GITHUB_REF is
    compared exactly. The LINE token never survives off main; the database URL only with the
    explicit allow_production_db input (ALLOW_PRODUCTION_DB), as in the workflows. Without a URL,
    app.db then stops the run instead of using SQLite."""
    guarded = env.get('PRODUCTION_DB_REQUIRED') == 'true' or env.get('MAIN_ONLY_SECRETS') == 'true'
    if not guarded or env.get('GITHUB_ACTIONS') != 'true' or env.get('GITHUB_REF') == 'refs/heads/main':
        return
    env.pop('LINE_CHANNEL_ACCESS_TOKEN', None)
    if env.get('ALLOW_PRODUCTION_DB') != 'true':
        env.pop('DATABASE_URL', None)


main_only_secrets()
@dataclass
class Settings:
    database_url: str = os.getenv('DATABASE_URL','sqlite:///./local.db')
    line_secret: str = os.getenv('LINE_CHANNEL_SECRET','')
    line_token: str = os.getenv('LINE_CHANNEL_ACCESS_TOKEN','')
    login_channel_id: str = os.getenv('LINE_LOGIN_CHANNEL_ID','')
    login_channel_secret: str = os.getenv('LINE_LOGIN_CHANNEL_SECRET','')
    login_callback: str = os.getenv('LINE_LOGIN_CALLBACK_URL','')
    public_app_url: str = os.getenv('PUBLIC_APP_URL','')
    api_public_url: str = os.getenv('API_PUBLIC_URL','')
    # 舊版 {存取金鑰: LINE userId} 身分對照；啟用LINE Login後停用網頁金鑰登入。
    users_json: str = os.getenv('USER_TOKENS_JSON','{}')
    @property
    def users(self):
        value=json.loads(self.users_json)
        if not isinstance(value,dict) or any(len(k)<24 or not isinstance(v,str) or not v.startswith('U') for k,v in value.items()):
            raise ValueError('USER_TOKENS_JSON 必須為 {至少24字元隨機金鑰: LINE userId}')
        return value
settings=Settings()
