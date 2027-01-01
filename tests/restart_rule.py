"""What a restart waits for, on each family with outputs (``beamfind.daemon``)."""

from beamfind import daemon


async def waits_only_for_beamfinds_own(
    app, output, *, press, turn_on, stop, change_live=None
):
    """An output that Beamfind turned on, or changed live, holds a restart until it reads
    off. One that the user turned on doesn't. ``stop`` gives the instrument back too."""

    async def answer():
        return await daemon.idle_answer(app, drain=False)

    async def holds(said):
        found = await answer()
        assert not found["idle"] and said in str(found["reasons"]), found
        await stop()
        assert (await answer())["idle"]

    await press()
    found = await answer()
    assert found["idle"] and f"{output} is on and isn't Beamfind's" in str(found), found
    if change_live is None:
        await stop()
    else:
        await change_live()
        await holds(f"{output} was on already when Beamfind changed it live at")
    await turn_on()
    await holds(f"Beamfind turned {output} on at")
