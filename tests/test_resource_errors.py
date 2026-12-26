"""A failing resource must tell the client why, on mcp 1.x and 2.x."""

import pytest
from mcp_compat import connect

import qgis_mcp.server as srv


@pytest.mark.parametrize(
    "uri",
    [
        "qgis://info",
        "qgis://project",
        "qgis://layers",
        "qgis://layers/gone/info",
        "qgis://layers/gone/features",
        "qgis://layers/gone/schema",
        "qgis://cache/gone",
    ],
)
@pytest.mark.asyncio
async def test_resource_failure_reaches_the_client(mock_connection, uri):
    mock_connection.send_command.return_value = {
        "status": "error",
        "message": "Layer not found: gone",
    }
    reason = "Cache ID not found: gone" if "cache" in uri else "Layer not found: gone"

    async with connect(srv.mcp) as client:
        with pytest.raises(Exception, match=reason):
            await client.read_resource(uri)
