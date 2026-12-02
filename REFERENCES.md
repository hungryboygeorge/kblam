# References

External documentation kblam was built against. Decision models are reached through OpenRouter's
System One/Decisions endpoint; TypeSafe publishes the Jev model and the SDK kblam uses. The default
model is Liquid d1.3-ultra since 2026-12-02, and the shipped thresholds were re-calibrated on it the
same day. Earlier notes cite these pages by the names in the last column (the file names of a local
mirror, retrieved 2026-09-23). "Jev" is the earlier name for the decision model; the code now calls
it the decider.

## TypeSafe (Jev) documentation

Index for agents: <https://docs.typesafe.ai/llms.txt>

| Page | Cited as |
|---|---|
| [Agent skill](https://docs.typesafe.ai/agent-skill.md) | `typesafe/agent-skill.md` |
| [API reference](https://docs.typesafe.ai/api.md) | `typesafe/api.md` |
| [How to build with TypeSafe](https://docs.typesafe.ai/concepts/how-to-build-with-system-one.md) | `typesafe/concepts_how-to-build-with-system-one.md` |
| [State](https://docs.typesafe.ai/concepts/state.md) | `typesafe/concepts_state.md` |
| [System One](https://docs.typesafe.ai/concepts/system-one.md) | `typesafe/concepts_system-one.md` |
| [Example use cases](https://docs.typesafe.ai/concepts/use-case-map.md) | `typesafe/concepts_use-case-map.md` |
| [Confidence](https://docs.typesafe.ai/confidence.md) | `typesafe/confidence.md` |
| [Cookbooks](https://docs.typesafe.ai/cookbooks.md) | `typesafe/cookbooks.md` |
| [Structure recovery](https://docs.typesafe.ai/cookbooks/autoformat.md) | `typesafe/cookbooks_autoformat.md` |
| [Autoresearch feature discovery](https://docs.typesafe.ai/cookbooks/autoresearch_feature_discovery.md) | `typesafe/cookbooks_autoresearch_feature_discovery.md` |
| [Double-checking citations](https://docs.typesafe.ai/cookbooks/citation_check.md) | `typesafe/cookbooks_citation_check.md` |
| [Classification using confidence](https://docs.typesafe.ai/cookbooks/classification_using_confidence.md) | `typesafe/cookbooks_classification_using_confidence.md` |
| [Classifying RAG passages](https://docs.typesafe.ai/cookbooks/classifying_rag_passages.md) | `typesafe/cookbooks_classifying_rag_passages.md` |
| [Self-consistency: choices](https://docs.typesafe.ai/cookbooks/consistency_choice_cookbook.md) | `typesafe/cookbooks_consistency_choice_cookbook.md` |
| [Self-consistency: nouls](https://docs.typesafe.ai/cookbooks/consistency_noul_cookbook.md) | `typesafe/cookbooks_consistency_noul_cookbook.md` |
| [Date extraction](https://docs.typesafe.ai/cookbooks/date_extraction_cookbook.md) | `typesafe/cookbooks_date_extraction_cookbook.md` |
| [Knowledge graph entity alignment](https://docs.typesafe.ai/cookbooks/entity_alignment.md) | `typesafe/cookbooks_entity_alignment.md` |
| [Function calling](https://docs.typesafe.ai/cookbooks/function_calling.md) | `typesafe/cookbooks_function_calling.md` |
| [Hierarchical classification](https://docs.typesafe.ai/cookbooks/hierarchical_classification.md) | `typesafe/cookbooks_hierarchical_classification.md` |
| [Guardrails for LLMs](https://docs.typesafe.ai/cookbooks/llm_guardrails.md) | `typesafe/cookbooks_llm_guardrails.md` |
| [Parallel questions](https://docs.typesafe.ai/cookbooks/parallel_questions.md) | `typesafe/cookbooks_parallel_questions.md` |
| [Pre-parsed value extraction](https://docs.typesafe.ai/cookbooks/pre_parsed_value_extraction_cookbook.md) | `typesafe/cookbooks_pre_parsed_value_extraction_cookbook.md` |
| [Re-ranking](https://docs.typesafe.ai/cookbooks/rerank_typesafe.md) | `typesafe/cookbooks_rerank_typesafe.md` |
| [SDE cascade](https://docs.typesafe.ai/cookbooks/sde_cascade.md) | `typesafe/cookbooks_sde_cascade.md` |
| [Line-by-line search](https://docs.typesafe.ai/cookbooks/semantic_find.md) | `typesafe/cookbooks_semantic_find.md` |
| [Skill suggestion](https://docs.typesafe.ai/cookbooks/skill_suggestion.md) | `typesafe/cookbooks_skill_suggestion.md` |
| [Demos](https://docs.typesafe.ai/demos.md) | `typesafe/demos.md` |
| [Smart home assistant demo](https://docs.typesafe.ai/demos/smart-home.md) | `typesafe/demos_smart-home.md` |
| [Introduction](https://docs.typesafe.ai/introduction.md) | `typesafe/introduction.md` |
| [Jev with coding agents](https://docs.typesafe.ai/introduction/coding-agents.md) | `typesafe/introduction_coding-agents.md` |
| [AI primer](https://docs.typesafe.ai/introduction/machine-learning-primer.md) | `typesafe/introduction_machine-learning-primer.md` |
| [Quick start](https://docs.typesafe.ai/introduction/quickstart.md) | `typesafe/introduction_quickstart.md` |
| [Legal](https://docs.typesafe.ai/legal.md) | `typesafe/legal.md` |
| [Jev 1.13 jaggedness](https://docs.typesafe.ai/model-jaggedness/jev-1.13.md) | `typesafe/model-jaggedness_jev-1.13.md` |
| [Models](https://docs.typesafe.ai/models.md) | `typesafe/models.md` |
| [Patterns](https://docs.typesafe.ai/patterns.md) | `typesafe/patterns.md` |
| [Composite scoring](https://docs.typesafe.ai/patterns/composite-scoring.md) | `typesafe/patterns_composite-scoring.md` |
| [Confidence-gated routing](https://docs.typesafe.ai/patterns/confidence-routing.md) | `typesafe/patterns_confidence-routing.md` |
| [Speculative fan-out](https://docs.typesafe.ai/patterns/fan-out.md) | `typesafe/patterns_fan-out.md` |
| [Intent routing](https://docs.typesafe.ai/patterns/intent-routing.md) | `typesafe/patterns_intent-routing.md` |
| [Primitives (Questions)](https://docs.typesafe.ai/primitives.md) | `typesafe/primitives.md` |
| [Advanced: structure](https://docs.typesafe.ai/primitives/advanced.md) | `typesafe/primitives_advanced.md` |
| [Choice](https://docs.typesafe.ai/primitives/choice.md) | `typesafe/primitives_choice.md` |
| [Noul](https://docs.typesafe.ai/primitives/noul.md) | `typesafe/primitives_noul.md` |
| [Score](https://docs.typesafe.ai/primitives/score.md) | `typesafe/primitives_score.md` |
| [Client SDKs](https://docs.typesafe.ai/sdk.md) | `typesafe/sdk.md` |
| [JavaScript SDK](https://docs.typesafe.ai/sdk/javascript.md) | `typesafe/sdk_javascript.md` |
| [TypeSafe Python SDK](https://docs.typesafe.ai/sdk/python.md) | `typesafe/sdk_python.md` |
| [API reference](https://docs.typesafe.ai/sdk/python/api.md) | `typesafe/sdk_python_api.md` |
| [Asynchronous client](https://docs.typesafe.ai/sdk/python/api/clients/async.md) | `typesafe/sdk_python_api_clients_async.md` |
| [Synchronous client](https://docs.typesafe.ai/sdk/python/api/clients/sync.md) | `typesafe/sdk_python_api_clients_sync.md` |
| [Constants](https://docs.typesafe.ai/sdk/python/api/constants.md) | `typesafe/sdk_python_api_constants.md` |
| [Exceptions](https://docs.typesafe.ai/sdk/python/api/exceptions.md) | `typesafe/sdk_python_api_exceptions.md` |
| [Retries](https://docs.typesafe.ai/sdk/python/api/retries.md) | `typesafe/sdk_python_api_retries.md` |
| [Common types](https://docs.typesafe.ai/sdk/python/api/types/common.md) | `typesafe/sdk_python_api_types_common.md` |
| [Questions](https://docs.typesafe.ai/sdk/python/api/types/questions.md) | `typesafe/sdk_python_api_types_questions.md` |
| [Answers and responses](https://docs.typesafe.ai/sdk/python/api/types/responses.md) | `typesafe/sdk_python_api_types_responses.md` |
| [Changelog](https://docs.typesafe.ai/sdk/python/changelog.md) | `typesafe/sdk_python_changelog.md` |
| [Usage](https://docs.typesafe.ai/sdk/python/usage.md) | `typesafe/sdk_python_usage.md` |

## Liquid (d1.3-ultra) documentation

The default model since 2026-12-02; d1.2-ultra was the default from 2026-11-24 until then. It speaks
the same System One/Decisions API as Jev. Liquid pages are cited by URL; there is no local mirror.

- [d1.3-ultra on OpenRouter](https://openrouter.ai/liquid/d1.3-ultra): model page, pricing, 65,536 input tokens per question
- [d1.3-ultra served snapshot](https://openrouter.ai/liquid/d1.3-ultra-20261130): the dated snapshot the shipped thresholds were measured on
- [OpenRouter Decisions API guide](https://openrouter.ai/docs/guides/features/decisions): request and answer shapes
- [Liquid Decisions guide](https://docs.liquid.ai/api/guides/decisions): the same API served directly by Liquid
- [Liquid d1 model page](https://docs.liquid.ai/lfm/models/d1): limits, pricing and typed answers
- [Your data](https://docs.liquid.ai/api/guides/your-data): how Liquid uses and retains request content

A machine that points `[decider] endpoint` at `https://api.liquid.ai/decisions` must also change the
project's `[decider] model` to `d1.3-ultra`, and `[decider] expected_served_model` and
`[decider.thresholds] served_model` to the snapshot that endpoint serves; the thresholds apply only
if that snapshot is the one they were measured on. The machine-config layer does not override the
model.

## OpenRouter documentation

Index for agents: <https://openrouter.ai/docs/llms.txt>

| Page | Cited as |
|---|---|
| [Submit a System One request](https://openrouter.ai/docs/api/api-reference/systemone/submit-a-system-one-request) | `openrouter/api_api-reference_systemone_submit-a-system-one-request.md` |
| [SystemOne](https://openrouter.ai/docs/client-sdks/python/sdks/systemone/README) | `openrouter/client-sdks_python_sdks_systemone_README.md` |
| [Gate Agent Tool Calls with Jev](https://openrouter.ai/docs/cookbook/building-agents/gate-tool-calls-with-jev) | `openrouter/cookbook_building-agents_gate-tool-calls-with-jev.md` |
| [Classify and Tag Text at Scale with Jev](https://openrouter.ai/docs/cookbook/evaluate-and-optimize/jev-classification) | `openrouter/cookbook_evaluate-and-optimize_jev-classification.md` |
| [Cut LLM Cost with a Jev-Verified Cascade](https://openrouter.ai/docs/cookbook/evaluate-and-optimize/jev-verified-cascade) | `openrouter/cookbook_evaluate-and-optimize_jev-verified-cascade.md` |
| [Jev Tutorial: Make Your First Decision Call on OpenRouter](https://openrouter.ai/docs/guides/community/jev-tutorial) | `openrouter/guides_community_jev-tutorial.md` |
| [Jev Documentation: Using the TypeSafe Decision Model on OpenRouter](https://openrouter.ai/docs/guides/community/jev) | `openrouter/guides_community_jev.md` |
| [Jev SDK for TypeScript and Python (TypeSafe SDK)](https://openrouter.ai/docs/guides/community/typesafe-sdk) | `openrouter/guides_community_typesafe-sdk.md` |

## Other

| Page | Cited as |
|---|---|
| [Jev (AI model) — Wikipedia](https://en.wikipedia.org/wiki/Jev_%28AI_model%29) | `wikipedia-jev.wikitext` |
| [OpenRouter: privacy and logging](https://openrouter.ai/docs/features/privacy-and-logging) | — |
