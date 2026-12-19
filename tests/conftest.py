import os,tempfile
# Tests never see production settings: order switches, keys, tokens, broker credentials, limits
# and databases are removed before anything from app/ is imported, and a local .env file is not
# loaded (app.config calls load_dotenv on import).
PRODUCTION_PREFIXES=('YUANTA_SPARK_','SPARK_MAX_','TRADE_','LINE_CHANNEL_ACCESS_TOKEN','GITHUB_DISPATCH_TOKEN',
                     'DATABASE_URL','FINMIND','GEMINI','OPENAI')
for _name in list(os.environ):
    if _name.startswith(PRODUCTION_PREFIXES):
        del os.environ[_name]
import dotenv
dotenv.load_dotenv=lambda *args,**kwargs:False
TEST_DATABASE='sqlite:///'+tempfile.mktemp(suffix='.db')
os.environ['DATABASE_URL']=TEST_DATABASE
os.environ['USER_TOKENS_JSON']='{"aaaaaaaaaaaaaaaaaaaaaaaa":"Ualice","bbbbbbbbbbbbbbbbbbbbbbbb":"Ubob"}'
os.environ['LINE_CHANNEL_SECRET']='test-secret'
# Tests authenticate with the legacy USER_TOKENS_JSON keys above.
os.environ['ALLOW_LEGACY_TOKEN_LOGIN']='1'
# The post-start LINE queue watcher is a production-only background thread.
os.environ['LINE_QUEUE_STARTUP_WATCH']='0'
import pytest
from app.db import Base,engine,init_db


import threading
_internet_attempts=[]
_outside_attempts=[]
_attempts_lock=threading.Lock()


def _block_internet():
    """Tests never reach the internet: only loopback and Unix sockets may connect.

    A test that needs an outside service must fake it. The attempt is refused
    and the test fails afterwards (see no_internet), even when the code under
    test swallows the error. Connections through a local proxy still pass, so
    CI (no proxy) is where this guard bites. Scope: socket connect() in this
    process; subprocesses, DNS lookups and UDP sendto() are not covered."""
    import ipaddress,socket
    original_connect,original_connect_ex=socket.socket.connect,socket.socket.connect_ex
    def allowed(address):
        if not isinstance(address,tuple):return True  # Unix socket path
        host=address[0]
        if isinstance(host,(bytes,bytearray)):host=host.decode('ascii','replace')
        host=str(host).rstrip('.').lower()
        if host=='localhost':return True
        try:return ipaddress.ip_address(host.split('%')[0]).is_loopback
        except ValueError:return False
    def refuse(address):
        with _attempts_lock:_internet_attempts.append(address)
        raise OSError(f'tests must not reach the internet: {address!r}')
    def connect(self,address):
        if not allowed(address):refuse(address)
        return original_connect(self,address)
    def connect_ex(self,address):
        if not allowed(address):refuse(address)
        return original_connect_ex(self,address)
    socket.socket.connect,socket.socket.connect_ex=connect,connect_ex


def pytest_configure(config):
    _block_internet()
    # numpy 2.5 deprecates bare-integer timedelta units. These two come from
    # pd.Timedelta calls inside exchange_calendars and streamlit, not from this
    # repository; our own calls pass explicit units. Remove once upstream fixes them.
    import re
    message=re.escape("The 'generic' unit for NumPy timedelta is deprecated, and will raise an error in the future. "
        "This includes implicit conversion of bare integers (e.g. `+ 1`). Please use a specific unit instead.")+r'\Z'
    for module in (r'exchange_calendars(\.|\Z)',r'streamlit(\.|\Z)'):
        config.addinivalue_line('filterwarnings','ignore:'+message+':DeprecationWarning:'+module)


def pytest_sessionfinish(session, exitstatus):
    # Attempts made outside any test (collection, background threads that
    # outlived their test) still fail the run.
    with _attempts_lock:late=_outside_attempts+_internet_attempts
    if late:
        print(f'\nERROR: internet connection attempted outside a test: {late!r}')
        session.exitstatus=1


@pytest.fixture(scope='session',autouse=True)
def dispose_shared_engine():
    yield
    engine.dispose()
@pytest.fixture(autouse=True)
def no_internet():
    with _attempts_lock:
        _outside_attempts.extend(_internet_attempts);_internet_attempts.clear()
    yield
    with _attempts_lock:
        attempts=list(_internet_attempts);_internet_attempts.clear()
    if attempts:
        pytest.fail(f'test tried to reach the internet: {attempts!r}; fake the service instead')


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    # Simulated refresh failures must not pollute the real CI job summary.
    monkeypatch.delenv('GITHUB_STEP_SUMMARY',raising=False)
    assert str(engine.url)==TEST_DATABASE,'tests must only ever drop their own temporary database'
    Base.metadata.drop_all(engine);init_db()
    yield


@pytest.fixture
def taiwan_market(monkeypatch):
    """Synthetic weekday-only exchange calendar for tests unrelated to calendars."""
    from app.db import put
    from app.services import freshness
    from datetime import datetime, timedelta
    now=freshness.local_now().replace(hour=14,minute=0,second=0,microsecond=0)
    # Most tests using this fixture assume a completed synthetic trading day.
    while now.weekday() >= 5:
        now -= timedelta(days=1)
    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)
    # Patch the clock behind local_now, including already-imported references.
    monkeypatch.setattr(freshness,'datetime',FixtureClock)
    for year in {2025,2026,2027,now.year,now.year-1}:
        put('recommendations:calendar:'+str(year),{'year':year,'closed':[],'opened':[],'at':0})


@pytest.fixture
def verified_actions():
    """Install explicit empty event coverage for synthetic price histories only."""
    from app.db import put
    from app.providers.corporate_actions import FEEDS
    def install(symbol,start,end):
        from app.db import get
        from app.providers.corporate_actions import CATALOG_FEEDS, CATALOG_CONTRACT, FEED_CONTRACT, catalog_key
        for feed in FEEDS:
            window={'start':start,'end':end}
            if feed in CATALOG_FEEDS:
                old=get(catalog_key(feed),{}) or {}
                put(catalog_key(feed),{'status':'ok','events':old.get('events',{}),'invalid':[],
                    'catalog_contract':CATALOG_CONTRACT,
                    'coverage_windows':old.get('coverage_windows',[])+[window]})
            else:
                put('corporate:feed:'+symbol+':'+feed,{'status':'ok','events':[],'coverage_windows':[window],
                    'feed_contract':FEED_CONTRACT})
    return install



@pytest.fixture(autouse=True)
def no_live_tpex_dated_report(monkeypatch):
    """The dated TPEx supplement is a live request; tests opt in by patching it."""
    from app.providers import taiwan_official
    real = taiwan_official.dated_tpex_snapshot
    def offline(day):
        raise RuntimeError('offline test: dated TPEx report not stubbed')
    monkeypatch.setattr(taiwan_official, 'dated_tpex_snapshot', offline)
    return real   # a test requesting this fixture can restore the real one
