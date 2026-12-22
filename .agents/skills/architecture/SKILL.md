---
name: architecture
description: >-
  System architecture and infrastructure reference for the Table Tennis Video Editor.
  Use when inspecting or modifying cloud infrastructure (EC2, ECR, S3, DynamoDB),
  database schemas, authentication/multi-tenant boundaries, FFmpeg rendering pipelines,
  or CI/CD deployment workflows.
---

# System Architecture & Infrastructure Reference

Read the authoritative specifications before making architectural or infrastructure changes:
- **System Architecture & Topology**: [`docs/architecture/ARCHITECTURE.md`](../../../docs/architecture/ARCHITECTURE.md)
- **Database Schema & Setup (DynamoDB / SQLite)**: [`docs/architecture/DB_SPECS.md`](../../../docs/architecture/DB_SPECS.md)

## Quick Reference Summary

### Core Components
- **Domain & Hosting**: `https://jonsentt.site` (Cloudflare HTTPS/DNS) backed by AWS EC2 (`t4g.small` ARM64 Graviton2, `us-east-2`) running Docker container `tt_app` (`-p 8000:80`).
- **Container Registry**: Amazon ECR (`475632990529.dkr.ecr.us-east-2.amazonaws.com/tt_video_editor`).
- **Media Storage**: Amazon S3 (`tt-video-editor-storage`) with direct 8MB multipart uploads and HTTP 307 pre-signed range streaming.
- **Database**: Amazon DynamoDB (`tt_video_editor_matches`) in production; SQLite (`metadata.db`) in local dev.
- **Security & Multi-Tenancy**: Google OAuth + `ALLOWED_BETA_EMAILS` whitelist with strict per-user `owner_id` / S3 key isolation.
- **Video Engine**: Python FFmpeg pipeline (`libx264 -preset superfast` on Linux / `h264_videotoolbox` on macOS) with bundled 1080p typography (`src/tt_video_editor/fonts/`).

### Key Files
- Architecture Spec: [`docs/architecture/ARCHITECTURE.md`](../../../docs/architecture/ARCHITECTURE.md)
- Database Spec: [`docs/architecture/DB_SPECS.md`](../../../docs/architecture/DB_SPECS.md)
- Deployment Pipeline: [`.github/workflows/deploy.yml`](../../../.github/workflows/deploy.yml)
- Remote Deployment Script: [`deploy.sh`](../../../deploy.sh)
- Local Development Script: [`start_dev.sh`](../../../start_dev.sh)
- Auth & Whitelist Module: [`app/auth.py`](../../../app/auth.py)
- Engineering Rules: [`GEMINI.md`](../../../GEMINI.md)
