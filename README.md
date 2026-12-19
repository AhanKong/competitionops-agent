# CompetitionOps Agent

A multi-agent system with Planner, Executor, and Auditor roles for competition operations.

## Live demo

https://competitionops.kongnianyuan67.workers.dev

## Run

```bash
python3 -m competitionops.app
```

## API

- `GET /`
- `GET /api/plan`
- `GET /api/audit`
- `POST /api/preflight`
- `POST /api/probe`

## Honest scope

- An LLM is not connected.
- The morning brief is not shipped.
- There is no authentication.
- The demo uses seeded data.

## License

MIT
