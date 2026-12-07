"""One-shot local provisioning. Never imported by the application."""
import importlib.util
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import struct
import sys
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg import sql
import yaml

STATE = Path('/state')
sys.path.insert(0, '/app')


class SetupError(ValueError):
    """Operator-safe instructions authored here, never an upstream response."""


def write(name, value):
    path = STATE / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding='utf-8')
    path.chmod(0o600)


def env(name, values):
    if any('\n' in str(v) or '\r' in str(v) for v in values.values()):
        raise SetupError('Multiline environment values are not supported')
    write(name, ''.join(f'{k}={v}\n' for k, v in values.items()))


def prepare():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    import certifi

    key = os.getenv('GEMINI_API_KEY', '')
    model = os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')
    if not key or key.startswith('replace-') or not model.startswith('gemini-'):
        raise SetupError('Set GEMINI_API_KEY and GEMINI_MODEL in the root .env file')
    private = STATE / 'setup/private.json'
    if private.exists():
        values = json.loads(private.read_text())
    else:
        values = {name: secrets.token_hex(32) for name in ('postgres', 'app', 'gateway_db', 'master', 'mcp', 'reader', 'root', 'login', 'metrics')}
        values.update(server_id=str(uuid4()), model_key='sk-'+secrets.token_hex(32), mcp_key='sk-'+secrets.token_hex(32))
        write('setup/private.json', json.dumps(values))
    if 'gateway_metrics_key' not in values:
        values['gateway_metrics_key'] = 'sk-'+secrets.token_hex(32)
        write('setup/private.json', json.dumps(values))
    if not (STATE / 'gateway/server.key').exists():
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Rev local development CA')])
        ca = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ca_key.public_key()).serial_number(
            x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=365)).add_extension(
            x509.BasicConstraints(ca=True, path_length=0), critical=True).add_extension(
            x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=None, decipher_only=None), critical=True).add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False).add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False).sign(ca_key, hashes.SHA256())
        certificate = x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'gateway')])).issuer_name(
            name).public_key(server_key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(
            now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=365)).add_extension(
            x509.SubjectAlternativeName([x509.DNSName('gateway'), x509.DNSName('localhost')]), critical=False).add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True).add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False).add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False).add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False).sign(ca_key, hashes.SHA256())
        write('gateway/server.key', server_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                           serialization.NoEncryption()).decode())
        write('gateway/server.crt', certificate.public_bytes(serialization.Encoding.PEM).decode())
        write('gateway/local-ca.pem', ca.public_bytes(serialization.Encoding.PEM).decode())
    extra = ''
    for path in sorted(Path('/extra-trust').glob('*.pem')):
        raw = path.read_bytes()
        if len(raw) > 128_000 or b'PRIVATE KEY' in raw:
            raise SetupError('Local trust files must contain bounded public CA certificates only')
        x509.load_pem_x509_certificates(raw)
        extra += raw.decode('ascii')+'\n'
    bundle = certifi.contents()+'\n'+(STATE/'gateway/local-ca.pem').read_text()+'\n'+extra
    write('app/ca.pem', bundle)
    write('gateway/ca.pem', bundle)
    write('setup/ca.pem', bundle)
    (STATE/'app/ca.pem').chmod(0o644)
    env('postgres/service.env', {'POSTGRES_PASSWORD': values['postgres']})
    env('gateway/service.env', {'DATABASE_URL': f"postgresql://rev_gateway:{values['gateway_db']}@postgres:5432/rev_gateway",
        'LITELLM_MASTER_KEY': values['master'], 'GEMINI_API_KEY': key})
    document = {'model_list': [{'model_name': 'revenue-primary', 'litellm_params': {
        'model': 'gemini/'+model, 'api_key': 'os.environ/GEMINI_API_KEY', 'max_retries': 0}}],
        'litellm_settings': {'drop_params': False, 'num_retries': 0, 'turn_off_message_logging': True,
                             'callbacks': ['prometheus'], 'require_auth_for_metrics_endpoint': True},
        'router_settings': {'num_retries': 0, 'fallbacks': []}, 'general_settings': {
            'master_key': 'os.environ/LITELLM_MASTER_KEY', 'database_url': 'os.environ/DATABASE_URL',
            'disable_prisma_schema_update': False, 'disable_spend_logs': True, 'disable_error_logs': True,
            'store_model_in_db': False, 'trusted_proxy_ranges': []}, 'mcp_servers': {}}
    endpoint = os.getenv('REVENUE_OTLP_ENDPOINT', '')
    if endpoint:
        document['litellm_settings']['callbacks'].append('gateway_telemetry.callback')
        write('gateway/gateway_telemetry.py', Path('/gateway_telemetry.py').read_text())
        with (STATE/'gateway/service.env').open('a', encoding='utf-8') as output:
            output.write('OTEL_EXPORTER=otlp_http\nOTEL_ENDPOINT='+endpoint+'\nOTEL_SERVICE_NAME=rev-gateway\n'
                         'OTEL_EXPORTER_OTLP_CERTIFICATE=/config/ca.pem\n'
                         'OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT\n')
            if os.getenv('REVENUE_OTLP_AUTH'):
                output.write('REVENUE_OTLP_AUTH='+os.environ['REVENUE_OTLP_AUTH']+'\n')
    write('gateway/config.yaml', yaml.safe_dump(document, sort_keys=False))
    env('mcp/service.env', {'DORIS_HOST': 'doris', 'DORIS_PORT': 9030, 'DORIS_USER': 'revenue_reader',
        'DORIS_PASSWORD': values['reader'], 'DORIS_DATABASE': 'revenue_dev', 'DORIS_FE_HTTP_PORT': 8030,
        'ENABLE_TOKEN_AUTH': 'true', 'ENABLE_JWT_AUTH': 'false', 'ENABLE_OAUTH_AUTH': 'false',
        'AUTH_TYPE': 'token', 'TOKEN_REV': values['mcp'], 'TOKEN_REV_EXPIRES_HOURS': 720,
        'TOKEN_FILE_PATH': '/app/data/tokens.json', 'ENABLE_HTTP_TOKEN_MANAGEMENT': 'false',
        'ENABLE_QUERY_CACHE': 'false', 'ENABLE_SECURITY_CHECK': 'true', 'MAX_RESULT_ROWS': 1001,
        'QUERY_TIMEOUT': 10, 'LOG_LEVEL': 'ERROR'})
    port = int(os.getenv('REVENUE_LOCAL_PORT', '8080'))
    if not 1024 <= port <= 65535:
        raise SetupError('REVENUE_LOCAL_PORT must be 1024–65535')
    settings = {'REVENUE_ENVIRONMENT': 'development', 'REVENUE_ORIGIN': f'http://127.0.0.1:{port}',
        'REVENUE_DEV_IDENTITY': '1', 'REVENUE_DEV_SUBJECT': 'developer', 'REVENUE_DEV_LOGIN_KEY': values['login'],
        'REVENUE_CONTENT_ADMINS': 'developer', 'REVENUE_DIAGNOSTIC_USERS': 'developer',
        'REVENUE_DATABASE_URL': f"postgresql+psycopg://rev_app:{values['app']}@postgres:5432/rev_app",
        'REVENUE_ENABLE_CONVERSATION': '1', 'REVENUE_GATEWAY_URL': 'https://gateway:4000',
        'REVENUE_CA_BUNDLE': '/run/rev/ca.pem', 'REVENUE_MODEL_ALIAS': 'revenue-primary',
        'REVENUE_MODEL_KEY': values['model_key'], 'REVENUE_MCP_KEY': values['mcp_key'],
        'REVENUE_MCP_SERVER_ID': values['server_id'], 'REVENUE_MODEL_MAX_INPUT_TOKENS': 1048576,
        'REVENUE_MODEL_MAX_INPUT_BYTES': 64000, 'REVENUE_MODEL_MAX_OUTPUT_TOKENS': 6000,
        'REVENUE_MODEL_REASONING_EFFORT': 'medium', 'REVENUE_METRICS_KEY': values['metrics'],
        'REVENUE_INTERNAL_HOSTS': 'app'}
    routes = [line.split() for line in Path('/proc/net/route').read_text().splitlines()[1:]]
    gateway = next(route[2] for route in routes if route[1] == '00000000')
    settings['REVENUE_DEV_PROXY_IP'] = socket.inet_ntoa(struct.pack('<L', int(gateway, 16)))
    for name in ('REVENUE_SESSION_SECONDS', 'REVENUE_TURN_TIMEOUT_SECONDS', 'REVENUE_OTLP_ENDPOINT', 'REVENUE_OTLP_AUTH'):
        if os.getenv(name):
            settings[name] = os.environ[name]
    from rev.app_config import Settings
    Settings.from_env(environ={k: str(v) for k, v in settings.items()})
    env('app/service.env', settings)
    write('app/login-key.txt', values['login']+'\n')
    write('setup/app-metrics.key', values['metrics'])
    write('setup/gateway-metrics.key', values['gateway_metrics_key'])
    write('doris/client.cnf', '[client]\npassword='+values['root']+'\n')
    write('doris/password.sql', "SET PASSWORD FOR 'root'@'%' = PASSWORD('"+values['root']+"');\n")
    spec = importlib.util.spec_from_file_location('fixture', '/fixture.py')
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    fixture.ROOT = Path('/app')
    fixture.generate(STATE/'setup/telecom.jsonl')
    statements = ["CREATE DATABASE IF NOT EXISTS revenue_dev;", """CREATE TABLE IF NOT EXISTS revenue_dev.IFRS_DASH (
revenue_date DATE NOT NULL, revn_type VARCHAR(40) NOT NULL, revn_subtype VARCHAR(60) NOT NULL,
payment_type VARCHAR(30) NOT NULL, inserted_at DATETIMEV2(6) NOT NULL, net_revenue DECIMAL(30,7) NULL)
UNIQUE KEY(revenue_date,revn_type,revn_subtype,payment_type) DISTRIBUTED BY HASH(revenue_date) BUCKETS 1
PROPERTIES ('replication_num'='1');""",
        "CREATE USER IF NOT EXISTS 'revenue_reader'@'%' IDENTIFIED BY '"+values['reader']+"';",
        "GRANT SELECT_PRIV ON internal.revenue_dev.IFRS_DASH TO 'revenue_reader'@'%';",
        "CREATE WORKLOAD GROUP IF NOT EXISTS revenue_agent PROPERTIES ('max_concurrency'='2','max_queue_size'='0','max_memory_percent'='35%');",
        "GRANT USAGE_PRIV ON WORKLOAD GROUP revenue_agent TO 'revenue_reader'@'%';",
        "SET PROPERTY FOR 'revenue_reader' 'query_timeout'='10','exec_mem_limit'='268435456','max_user_connections'='5','default_workload_group'='revenue_agent';"]
    rows = [json.loads(line) for line in (STATE/'setup/telecom.jsonl').read_text().splitlines()]
    for offset in range(0, len(rows), 300):
        def literal(value):
            return 'NULL' if value is None else "'"+str(value).replace("'", "''")+"'"
        statements.append('INSERT INTO revenue_dev.IFRS_DASH VALUES '+','.join(
            '('+','.join(literal(v) for v in row.values())+')' for row in rows[offset:offset+300])+';')
    write('doris/data.sql', '\n'.join(statements))
    print('Prepared local credentials, certificates and reproducible fictional data. No credentials printed.')


def database():
    values = json.loads((STATE/'setup/private.json').read_text())
    with psycopg.connect(host='postgres', dbname='postgres', user='postgres', password=values['postgres'],
                         connect_timeout=3, autocommit=True) as db:
        for user, database, password in (('rev_app', 'rev_app', values['app']), ('rev_gateway', 'rev_gateway', values['gateway_db'])):
            if not db.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (user,)).fetchone():
                db.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(sql.Identifier(user), sql.Literal(password)))
            if not db.execute('SELECT 1 FROM pg_database WHERE datname=%s', (database,)).fetchone():
                db.execute(sql.SQL('CREATE DATABASE {} OWNER {}').format(sql.Identifier(database), sql.Identifier(user)))
    print('Prepared dedicated application and gateway databases.')


def connect():
    from dotenv import dotenv_values
    from agno.db.postgres import PostgresDb
    from rev.app_config import Settings
    from rev.app_store import Store
    from rev.native_runtime import provision_native
    values = json.loads((STATE/'setup/private.json').read_text())
    import ssl
    verify = ssl.create_default_context(cafile=str(STATE/'setup/ca.pem'))
    with httpx.Client(base_url='https://gateway:4000', verify=verify, trust_env=False, timeout=45,
                      headers={'Authorization': 'Bearer '+values['master']}) as client:
        # Server/key identities are stable across restarts. Existing registration is verified.
        response = client.get('/v1/mcp/server')
        response.raise_for_status()
        existing = [server for server in response.json() if server['server_id'] == values['server_id']]
        if not existing:
            response = client.post('/v1/mcp/server', json={'server_id': values['server_id'], 'server_name': 'rev_doris',
                'alias': 'rev_doris', 'url': 'http://doris-mcp:3000/mcp', 'transport': 'http',
                'auth_type': 'bearer_token', 'credentials': {'auth_value': values['mcp']},
                'allowed_tools': ['exec_query'], 'allow_all_keys': False})
            response.raise_for_status()
            existing = [response.json()]
        server = existing[0]
        if (len(existing) != 1 or server['server_id'] != values['server_id']
                or server['url'] != 'http://doris-mcp:3000/mcp' or server['transport'] != 'http'
                or server['auth_type'] != 'bearer_token' or server['allowed_tools'] != ['exec_query']
                or server['allow_all_keys'] is not False):
            raise SetupError('Existing MCP registration differs from the approved local contract')
        for key, models, routes, servers in (
            (values['model_key'], ['revenue-primary'], ['/v1/models', '/v1/chat/completions', '/chat/completions'], []),
            (values['mcp_key'], [], ['/mcp-rest/tools/list', '/mcp-rest/tools/call'], [values['server_id']]),
            (values['gateway_metrics_key'], [], ['/metrics'], [])):
            metrics = routes == ['/metrics']
            probe = '/metrics/' if metrics else '/mcp-rest/tools/list' if servers else '/v1/models'
            params = {'server_id': values['server_id']} if servers else {}
            response = client.get(probe, headers={'Authorization': 'Bearer '+key}, params=params)
            if response.status_code == 401:
                created = client.post('/key/generate', json={'key': key, 'models': models, 'allowed_routes': routes,
                                                            'object_permission': {'mcp_servers': servers}})
                created.raise_for_status()
                response = client.get(probe, headers={'Authorization': 'Bearer '+key}, params=params)
            response.raise_for_status()
            if models and {item['id'] for item in response.json()['data']} != {'revenue-primary'}:
                raise SetupError('Existing model credential has unexpected model access')
            denied = '/v1/models' if servers or metrics else '/mcp-rest/tools/list'
            response = client.get(denied, headers={'Authorization': 'Bearer '+key}, params={'server_id': values['server_id']})
            if response.status_code not in (401, 403):
                raise SetupError('Gateway credentials are not separated by approved route')
        response = client.get('/mcp-rest/tools/list', headers={'Authorization': 'Bearer '+values['mcp_key']},
                              params={'server_id': values['server_id']})
        response.raise_for_status()
        tools = response.json().get('tools', [])
        if len(tools) != 1 or not tools[0]['name'].endswith('exec_query'):
            raise SetupError('Approved MCP tool contract failed')
    os.environ.update({k: v for k, v in dotenv_values(STATE/'app/service.env', interpolate=False).items() if v is not None})
    settings = Settings.from_env()
    store = Store(settings.database_url)
    try:
        store.migrate()
        provision_native(PostgresDb(db_engine=store.engine, db_schema='public', create_schema=False))
        store.set_queries_enabled('local-setup', True)
    finally:
        store.engine.dispose()
    print('Gateway registration, scoped tools and persistent app storage prepared.')


def status():
    from dotenv import dotenv_values
    values = dotenv_values(STATE/'app/service.env', interpolate=False)
    origin = values['REVENUE_ORIGIN']
    until = time.monotonic()+50
    with httpx.Client(trust_env=False, timeout=3, headers={'Host': urlsplit(origin).netloc}) as client:
        while time.monotonic() < until:
            try:
                response = client.get('http://app:8080/health/ready')
                if response.status_code == 200 and response.json().get('query_status') == 'available':
                    print('Open '+origin+'. Sign-in key: .local/demo/app/login-key.txt. No key printed.')
                    return
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(.5)
    raise SetupError('App queries did not qualify; inspect Service diagnostics at '+origin+'/admin')


def main():
    logging.disable(logging.CRITICAL)
    operations = {'prepare': prepare, 'database': database, 'connect': connect, 'status': status}
    try:
        operations[sys.argv[1]]()
    except SetupError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except httpx.HTTPStatusError as error:
        print('Local '+sys.argv[1]+' failed: upstream HTTP '+str(error.response.status_code)+
              '. Check the affected service privately; response content withheld.', file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print('Local setup failed: '+type(error).__name__+'. Private credentials and upstream responses withheld.', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
