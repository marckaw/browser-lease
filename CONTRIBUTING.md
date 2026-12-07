# Contributing to browser-lease

Open an issue first. Describe the problem or the change you want, and wait for a reply before you write code. That saves you work on a change I may not take.

Pull requests from outside contributors need the contributor agreement in [CLA.md](CLA.md). To agree, post the sentence from its "How to agree" section as a comment on your pull request. I won't review a pull request without it.

## How changes land

I keep my working copy in a private repository and publish releases from it. If I accept your change, I apply it there, and it ships in the next release with a changelog line that credits you and links your pull request. Then I close the pull request. That's the process, not a rejection.

## Before you open a pull request

1. Run the fast tests:

   ```
   uv run pytest -q -m "not browser"
   ```

2. Run the linter: `uv run ruff check .`
3. Add or update a test for the behavior you changed.
4. Keep the change to one topic.

## Reporting a security problem

Don't open a public issue. Use GitHub's private vulnerability reporting on this repository.
