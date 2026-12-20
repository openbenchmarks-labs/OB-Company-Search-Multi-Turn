# tools

One `<tool>.yaml` file per search tool. Keeping each tool in its own file makes it easy to compare setups and open pull requests without merge conflicts.

Each file lists the tool's setups. A setup names the search endpoint and its settings, the API key it needs, how pages are fetched, and its list price per search and per page fetch.

A setup with `native_fetch: true` reads pages through the tool's own fetch API. A setup without one has no `web_fetch` tool and runs in search-only mode only (`search_only: true`).

A setup with `search_only: true` runs in search-only mode only: the runner won't start it in search+fetch and the judge won't put it on a search+fetch board. Brave and SERP have no fetch API, and Parallel runs search-only as its docs recommend.

A setup with `site_operator_policy` moves `site:` filters out of the agent's query into the tool's own domain filter, for Parallel, whose docs ask for that. Every other tool gets `site:` in the query as the agent wrote it.

Parallel's and TinyFish's search APIs take a research objective alongside keyword queries, so their adapters set `OBJECTIVE_SEARCH = True`: on their setups the agent's `web_search` asks for an `objective` and a short `search_query` (sent as `objective`/`search_queries` on Parallel and `purpose`/`query` on TinyFish), and `web_fetch` asks for an `objective`. If the agent leaves an objective empty, the query (search) or the question (fetch) is sent instead and the call is listed in the run's `objective_fallbacks`.

`none.yaml` is the baseline: the same agent and model with no search and no fetch (`web_search: false`), run beside the tools so the board shows how much each one adds.

`openai.yaml` is the second baseline: the same model with OpenAI's hosted `web_search` tool instead of a search API (`native_search: true`). The agent's prompt and answer schema are unchanged; the whole question runs in one Responses call capped at the search budget (`max_tool_calls`), so there is no per-turn limit and no per-search latency. It needs the OpenAI API itself: set `OPENAI_API_KEY` and no `AZURE_OPENAI_*` variables.

To add or update a tool: edit `tools/<tool>.yaml`, run the offline tests, and open a pull request. A new search API also needs an adapter in `harness/adapters/`.
