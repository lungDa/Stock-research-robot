"""One workflow_dispatch POST on main (shared by trade_wake and watch_disclosures).

Callers keep their own error types for a non-204 answer; this only sends the request
and returns GitHub's status code; send_retrying() is the shared bounded retry. Nothing from
the reply is logged.
ranking_wake keeps its own client (it reads run ids and tells refusals apart).
"""


def post(workflow, env):
    import requests
    token = env.get('GITHUB_TOKEN', '').strip()
    repo = env.get('GITHUB_REPOSITORY', '').strip()
    if not token or not repo:
        raise RuntimeError('not_configured')
    reply = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                          json={'ref': 'main'}, timeout=(5, 15),
                          headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                   'X-GitHub-Api-Version': '2022-11-28'})
    return reply.status_code



def send_retrying(send, workflow, env, sleep, tries=3):
    """Dispatch with bounded retries (5 s, 20 s); raises the last error."""
    for attempt in range(tries):
        try:
            return send(workflow, env)
        except Exception:
            if attempt == tries - 1:
                raise
            sleep(5 * 4 ** attempt)
