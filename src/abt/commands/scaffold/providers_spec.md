## providers/<name>.py (only when explicitly allowed — last resort, reuse an existing `type:` first)
Project-local plugin: every `providers/*.py` file is scanned automatically at compile
time, no packaging or entry-points needed. One new `type:` per file, registered against
the group matching what you're building:

    # a new sources:/exposures: type — decorate the function directly
    from abt.sources.registry import source_provider

    @source_provider("my_api")
    def my_api_source(*, credentials: dict[str, str], config: dict) -> str: ...

    from abt.exposures.dispatcher import exposure_dispatcher

    @exposure_dispatcher("my_sink")
    def my_sink_exposure(*, result, config: dict, credentials: dict[str, str]) -> None: ...

    # a new context/retriever/transformer type — these contracts are duck-typed
    # (hasattr(obj, "fetch"/"retrieve"/"transform")), so a bare class would also pass
    # discovery but crash missing `self` at call time. Register an INSTANCE, not the class:
    from abt.retrievers.registry import retriever_provider

    class MyRetriever:
        def retrieve(self, *, query: str, config: dict, project_root, credentials: dict) -> str: ...

    my_retriever = retriever_provider("my_retriever")(MyRetriever())

Same instance-registration shape for `abt.context.registry.context_provider` (`fetch` /
`source_string`) and `abt.transformers.registry.transformer_provider` (`transform`).
