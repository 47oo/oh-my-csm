async def preview_and_commit(client, *, json, headers):
    preview = await client.post("/api/v1/excel/preview", json=json, headers=headers)
    assert preview.status_code == 200, preview.text
    return await client.post(
        "/api/v1/excel/commit",
        json={**json, "preview_token": preview.json()["preview_token"]},
        headers=headers,
    )
