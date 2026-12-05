# FlashQuery

[![CI](https://github.com/Samueliyiola/FlashQuery/actions/workflows/ci.yml/badge.svg)](https://github.com/Samueliyiola/FlashQuery/actions/workflows/ci.yml)

Automated PostgreSQL Query Optimization & Validation Agent

## Development

```bash
docker compose up -d --wait                                    # start the lab + sandbox databases
docker exec pg_optimizer_lab psql -U postgres -d testdb -f /data/generate_lab.sql   # seed it
pip install -e ".[dev]"
ruff check .                                                   # lint
pytest                                                         # tests (DB tests skip if the lab DB is down)
```
