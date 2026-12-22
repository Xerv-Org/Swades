# Free Google Workspace MCP Setup (Zero Billing / No Credit Card)

Swades supports all 12 Google Workspace & YouTube services using **free Google Cloud OAuth 2.0 (Testing / External mode)** — no billing account or credit card required.

## 1. Create a Free Google Cloud Project
1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create a new project (do **not** attach a billing account).
2. Enable these free APIs under **APIs & Services → Library**:
   - Gmail API
   - Google Drive API
   - Google Calendar API
   - Google Docs API
   - Google Sheets API
   - Google Slides API
   - Google Tasks API
   - Google Forms API
   - People API (Contacts)
   - Google Chat API *(optional, Workspace accounts)*
   - Google Meet REST API
   - YouTube Data API v3

## 2. Configure OAuth Consent Screen (Free Testing Mode)
1. Go to **APIs & Services → OAuth consent screen**.
2. Choose **External** (works with personal `@gmail.com` accounts).
3. Fill App name (e.g. `Swades Local`) and support email.
4. Under **Test users**, add your own Gmail address (keeps the app in free Testing mode — no verification or billing needed for up to 100 test users).

## 3. Create OAuth Client Credentials
1. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**.
2. Application type: **Web application** (for daemon `/api/connectors/google_workspace/auth/callback`) or **Desktop app** (for local `uvx workspace-mcp`).
3. Add authorized redirect URI:
   `http://127.0.0.1:6081/api/connectors/google_workspace/auth/callback`
4. Copy your `Client ID` and `Client Secret` into `.env`:
   ```bash
   GOOGLE_OAUTH_CLIENT_ID=...
   GOOGLE_OAUTH_CLIENT_SECRET=...
   ```

## 4. Connect in Swades
- **Unified local MCP (`google_workspace`):** Runs `uvx workspace-mcp --tool-tier core` covering all 12 services.
- **Official Remote MCP (`google_gmail`, `google_drive`, etc.):** Uses `https://<service>-mcp.googleapis.com/mcp` with OAuth 2.0 tokens stored encrypted in `TokenVault`.
