"""MCP server entry point exposing the `check_names` tool."""

import functools
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from dibs import checks
from dibs.models import NameReport, Verdict

mcp = FastMCP(
    "dibs",
    stateless_http=True,
    json_response=True,
    # dibs.app checks the Host header against PUBLIC_BASE_URL, and the bearer token, in front of
    # /mcp; the SDK's check would need the public host before PUBLIC_BASE_URL is read.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

# Each name fans out to a Companies House search and an RDAP lookup per ending, again for each
# suffix variant; the caps keep one call from burning the Companies House quota or getting the
# server blocked by RDAP operators. 160 characters is Companies House's longest company name.
MAX_NAMES = 20
MAX_NAME_LENGTH = 160
MAX_ENDINGS = 10
MAX_ENDING_LENGTH = 63
MAX_SUFFIXES = 5
MAX_SUFFIX_LENGTH = 50

Names = Annotated[
    list[Annotated[str, Field(max_length=MAX_NAME_LENGTH)]], Field(max_length=MAX_NAMES)
]
Endings = Annotated[
    list[Annotated[str, Field(max_length=MAX_ENDING_LENGTH)]], Field(max_length=MAX_ENDINGS)
]
Suffixes = Annotated[
    list[Annotated[str, Field(max_length=MAX_SUFFIX_LENGTH)]], Field(max_length=MAX_SUFFIXES)
]

CHECK_NAMES_DESCRIPTION = (
    "Check candidate business names against Companies House, domains (over RDAP) and UK "
    "trademarks (classes 9 and 42).\n\n"
    "Returns one report per name, in the order given, with a verdict "
    f"({', '.join(v.value for v in Verdict)}) and the evidence and links behind each result. "
    "`endings` are the domain endings to try, with the leading dot "
    f"(default {', '.join(checks.DEFAULT_DOMAIN_ENDINGS)}). "
    "When a name is taken at Companies House, its report also lists `variants`: the name with "
    f"each of `suffixes` appended (default {', '.join(checks.DEFAULT_SUFFIXES)}), each with its "
    "own verdict. "
    f"Up to {MAX_NAMES} names, {MAX_ENDINGS} endings and {MAX_SUFFIXES} suffixes per call. "
    "Read-only: never registers, buys or reserves anything. "
    "Checking a name discloses it, and each variant, to Companies House and to the RDAP "
    "server of each domain ending tried."
)


@mcp.tool(
    description=CHECK_NAMES_DESCRIPTION,
    annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True),
)
async def check_names(
    names: Names, endings: Endings | None = None, suffixes: Suffixes | None = None
) -> list[NameReport]:
    domain_check = checks.rdap_domain_check
    if endings is not None:
        domain_check = functools.partial(checks.rdap_domain_check, endings=tuple(endings))
    return await checks.check_names(
        names,
        domain_check=domain_check,
        suffixes=checks.DEFAULT_SUFFIXES if suffixes is None else tuple(suffixes),
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
