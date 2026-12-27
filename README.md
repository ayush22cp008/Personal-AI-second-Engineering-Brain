# Personal AI Engineering Brain

Milestone 1 local foundation containing two independently configurable and independently startable applications:

- **`frontend/`** — Minimal Next.js + TypeScript application.
- **`backend/`** — Minimal Python FastAPI application exposing `GET /api/v1/health`.

## Prerequisites

- **Node.js** (v20+ recommended) and **npm**
- **Python** (3.11+ recommended)

## Folder Layout

```text
.
├── .gitignore
├── README.md
├── backend/
│   ├── .env.example
│   ├── requirements.txt
│   └── app/
│       ├── __init__.py
│       └── main.py
└── frontend/
    ├── .env.example
    ├── next.config.ts
    ├── package.json
    ├── tsconfig.json
    └── src/
        └── app/
            ├── globals.css
            ├── layout.tsx
            └── page.tsx
```

## Independent Startup

Frontend and backend are started in separate terminals and do not depend on each other to boot.

### Backend (FastAPI)

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Health check URL: `http://127.0.0.1:8000/api/v1/health`

Verify locally:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/v1/health
```

Expected response: `{"status":"ok"}`

### Frontend (Next.js + TypeScript)

```powershell
cd frontend
npm install
Copy-Item .env.example .env.local
npm run dev
```

Local URL: `http://localhost:3000`

Build for production:

```powershell
cd frontend
npm run build
```

## Scope Note

This repository currently contains only the Milestone 1 foundation and configuration. No database, LLM/provider SDK, chat UI, authentication, or orchestration features are included yet.
