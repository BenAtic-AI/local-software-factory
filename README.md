# Local Software Factory

A single-user application for developing small features with GitHub Copilot or ChatGPT through Codex. It analyzes a work item, implements changes in a Git worktree, runs checks, and asks you to review the candidate before committing it.

**Use trusted projects only.** Project builds and tests run as the same container user as the service. They can read data and credentials available to that user. Don't use this to run outside contributors' pull requests with your accounts connected, mount your home directory, or expose the dashboard to the internet. See [Security and privacy](SECURITY.md).

## Try it without credentials

With Docker Desktop running Linux containers, open a terminal in this checkout. The first build needs internet access. Use a fresh Compose project name so the demo doesn't reuse data from another installation:

```sh
docker compose -p factory-demo up --build -d
docker compose -p factory-demo exec factory cat /data/ui-password
```

Open **http://127.0.0.1:8080**. Sign in as `factory` with the printed password (or your own `FACTORY_PASSWORD` if configured). Choose **Run the demo**. You'll see an initially failing test, a correction, and a candidate awaiting your review. The demo runs real tests but makes no model requests and cannot publish to GitHub.

Stop with `docker compose -p factory-demo down`. This retains data. Adding `-v` **deletes** the project's named volumes, including any stored sign-ins.

## Try it with a provider and GitHub

Live runs send selected project context to the provider you choose. To try the full PR flow, use a **disposable, trusted github.com repository with a `main` branch**. The factory won't create it for you.

1. Create a short-lived fine-grained GitHub token scoped to that repository alone: Contents and Pull requests read/write, Metadata read-only. Save it in a file outside all checkouts. Set `FACTORY_GITHUB_TOKEN_SOURCE` in your shell to the **file path**, not the token. Never put tokens in issues, specifications, command arguments, or Git URLs.
2. Start a separate instance on port 8090:

   ```sh
   docker compose -p factory-pr-demo -f compose.github-test.yaml up --build -d
   docker compose -p factory-pr-demo -f compose.github-test.yaml exec factory cat /data/ui-password
   docker compose -p factory-pr-demo -f compose.github-test.yaml exec factory factory login --provider codex
   ```

   For GitHub Copilot use `--provider copilot`. Follow the device-login instructions using an account that permits this use. Provider sign-in is separate from the GitHub token.
3. Open **http://127.0.0.1:8090** and sign in as `factory`. Bind the disposable repository, choose a provider and profile, and enter a small specification. The specification becomes part of the feature branch: use synthetic data.
4. Start a work item, then inspect the candidate and checks. **Approve candidate** creates a local commit. **Prepare publication** shows the destination. Only a separate authorization publishes the branch and opens its PR. You merge on GitHub; the factory does not merge for you.
5. To dispose of this test, stop the dedicated instance, delete only its disposable volumes if desired, and revoke the test token on GitHub.

## Develop and test

This is a source distribution; the Dockerfile builds the web assets. For native development, use a fresh Python 3.11+ virtual environment, Node 24, npm and Git. From the repository root:

```sh
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
npm --prefix frontend ci
npm --prefix frontend run build
python -m unittest discover -s tests -v
```

Browser tests are in `frontend/e2e`. From `frontend`, install Chromium with `npx playwright install chromium` and run `npm run test:e2e`. Set `FACTORY_E2E_PYTHON` to the virtual environment's Python executable if needed. Use disposable data; never point tests at a real factory instance.

## License

The project's original source and documentation are available under the [MIT License](LICENSE). Third-party dependencies and provider services retain their own licenses and terms.
