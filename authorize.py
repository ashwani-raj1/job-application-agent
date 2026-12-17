from google_auth_oauthlib.flow import InstalledAppFlow
from pathlib import Path
flow=InstalledAppFlow.from_client_secrets_file('credentials.json',['https://www.googleapis.com/auth/gmail.readonly','https://www.googleapis.com/auth/gmail.send'])
creds=flow.run_local_server(port=0,access_type='offline',prompt='consent')
Path('token.json').write_text(creds.to_json())
print('Created token.json. Keep it private; use its contents as GMAIL_TOKEN_JSON in cloud secrets.')
