# Where `napster_primitive.py` came from

Vendored from `wikibagel/primitives`, `napster/primitive/napster_primitive.py`,
at commit `5a7a6a3`.

It is written to be vendored: stdlib-only, no package layout, no entry points,
"so it can be vendored into another networking tool as a single module". This
app is that tool. `serve.py` beside it is the entry point the primitive
deliberately does not carry.

To refresh it, copy the file from that repo again and update the commit above.
Do not edit the copy here: fixes belong upstream, where the brief and the
thirteen conformance checks in `primitive/smoke_test.py` live.
