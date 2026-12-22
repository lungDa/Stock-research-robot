"""One workflow_dispatch POST on main (shared by trade_wake and watch_disclosures).

Callers keep their own error types for a non-204 answer; this only sends the request
and returns GitHub's status code. No retries here, and nothing from the reply is logged.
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
