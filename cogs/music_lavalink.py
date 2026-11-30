# pyright: reportGeneralTypeIssues=false, reportOptionalMemberAccess=false, reportOptionalSubscript=false, reportAttributeAccessIssue=false, reportReturnType=false
import asyncio
import datetime
import os
from typing import Any, Dict, List, Optional, Set, Union

import discord
from discord.ext import commands
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
import wavelink

from cogs.guild_state import GuildStateManager, GuildState
from cogs.utils import (
    ensure_voice,
    spotify_track_url_from_query,
    spotify_resource_id_from_query,
    spotify_public_track_query,
    spotify_public_collection_queries,
    spotify_public_queries,
    get_autoplay_recommendations,
    extract_youtube_video_id,
)
from cogs.lyrics import search_lyrics, split_chunks





class MusicLavalink(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.states = GuildStateManager()
        self.node_connected = False

        client_id = os.getenv("SPOTIPY_CLIENT_ID")
        client_secret = os.getenv("SPOTIPY_CLIENT_SECRET")
        if client_id and client_secret:
            self.sp = spotipy.Spotify(
                auth_manager=SpotifyClientCredentials(client_id=client_id, client_secret=client_secret)
            )
        else:
            self.sp = None
            print("Spotify credentials not found. Spotify support disabled.")

    async def cog_load(self) -> None:
        self.bot.loop.create_task(self._connect_lavalink())

    async def _connect_lavalink(self) -> None:
        await self.bot.wait_until_ready()

        if wavelink.Pool.nodes:
            self.node_connected = True
            return

        host = os.getenv("LAVALINK_HOST", "lavalink")
        port = int(os.getenv("LAVALINK_PORT", "2333"))
        password = os.getenv("LAVALINK_PASSWORD", "youshallnotpass")
        secure = os.getenv("LAVALINK_SECURE", "false").lower() == "true"

        node = wavelink.Node(uri=f"{'https' if secure else 'http'}://{host}:{port}", password=password)

        for attempt in range(1, 11):
            try:
                await wavelink.Pool.connect(nodes=[node], client=self.bot)
                self.node_connected = True
                print(f"Connected to Lavalink node on attempt {attempt}.")
                return
            except Exception as e:
                print(f"Lavalink connect failed (attempt {attempt}/10): {e}")
                await asyncio.sleep(3)

        print("Failed to connect to Lavalink. Music commands will be unavailable until node is reachable.")

    async def _ensure_player(self, ctx: commands.Context) -> wavelink.Player:
        if not self.node_connected and not wavelink.Pool.nodes:
            raise commands.CommandError("Lavalink is not connected yet. Please try again in a few seconds.")

        player = ctx.voice_client
        if isinstance(player, wavelink.Player):
            return player

        if not isinstance(ctx.author, discord.Member) or not ctx.author.voice or not ctx.author.voice.channel:
            raise commands.CommandError("You need to be in a voice channel to use this command.")

        if not ctx.guild:
            raise commands.CommandError("This command can only be used in a server.")

        channel = ctx.author.voice.channel
        player = await channel.connect(cls=wavelink.Player, self_deaf=True)
        state = self.states.get_or_create(ctx.guild.id)
        await player.set_volume(int(state.volume * 100))
        return player

    def _is_url(self, query: str) -> bool:
        return query.startswith("http://") or query.startswith("https://")

    def _requester_from_track(self, track: Optional[wavelink.Playable]) -> Optional[int]:
        if not track:
            return None

        extras = getattr(track, "extras", None)
        if isinstance(extras, dict):
            return extras.get("requester_id")
        if extras is not None:
            return getattr(extras, "requester_id", None)
        return None

    async def _search_single_track(self, query: str) -> Optional[wavelink.Playable]:
        searches = [query] if self._is_url(query) else [f"ytsearch:{query}", query]

        for term in searches:
            result = await wavelink.Playable.search(term)
            if not result:
                continue

            if isinstance(result, wavelink.Playlist):
                return result.tracks[0] if result.tracks else None

            return result[0]

        return None

    async def _spotify_to_queries(self, query: str) -> List[str]:
        if not self.sp:
            raise commands.CommandError("Spotify support is not configured (missing credentials).")

        sp = self.sp
        loop = asyncio.get_event_loop()
        queries: List[str] = []

        if "track" in query:
            track = await loop.run_in_executor(None, lambda: sp.track(query))
            if track and isinstance(track, dict):
                queries.append(f"{track['artists'][0]['name']} - {track['name']}")
        elif "playlist" in query:
            results = await loop.run_in_executor(None, lambda: sp.playlist_tracks(query))
            if results and isinstance(results, dict):
                items = list(results.get("items", []))
                while results.get("next"):
                    results = await loop.run_in_executor(None, lambda: sp.next(results))
                    if results and isinstance(results, dict):
                        items.extend(results.get("items", []))
                    else:
                        break

                for item in items:
                    if isinstance(item, dict):
                        track_item = item.get("track")
                        if isinstance(track_item, dict):
                            queries.append(f"{track_item['artists'][0]['name']} - {track_item['name']}")
        elif "album" in query:
            results = await loop.run_in_executor(None, lambda: sp.album_tracks(query))
            if results and isinstance(results, dict):
                items = list(results.get("items", []))
                while results.get("next"):
                    results = await loop.run_in_executor(None, lambda: sp.next(results))
                    if results and isinstance(results, dict):
                        items.extend(results.get("items", []))
                    else:
                        break

                for album_track in items:
                    if isinstance(album_track, dict):
                        queries.append(f"{album_track['artists'][0]['name']} - {album_track['name']}")

        return queries

    async def _start_next(self, guild_id: int, player: wavelink.Player) -> None:
        if player.playing or player.paused:
            return

        state = self.states.get_or_create(guild_id)

        if player.queue.is_empty:
            if state.autoplay:
                if hasattr(player, "auto_queue") and not player.auto_queue.is_empty:
                    auto_track = player.auto_queue.get()
                    await player.queue.put_wait(auto_track)
                else:
                    seed_item = state.current_song or (state.track_history[-1] if state.track_history else None)
                    seed_query: Optional[str] = None
                    seed_title: Optional[str] = None

                    if seed_item:
                        seed_query = (
                            getattr(seed_item, "identifier", None)
                            or getattr(seed_item, "uri", None)
                            or getattr(seed_item, "title", None)
                        )
                        seed_title = getattr(seed_item, "title", None)
                        if isinstance(seed_item, dict):
                            seed_query = seed_item.get("videoId") or seed_item.get("title")
                            seed_title = seed_item.get("title")

                    if seed_query:
                        recs = await get_autoplay_recommendations(
                            seed=seed_query,
                            limit=3,
                            exclude_ids=state.played_ids,
                        )
                        for rec in recs:
                            playable = await self._search_single_track(rec["url"])
                            if playable:
                                playable.extras = {"is_autoplay": True, "seed_title": seed_title}
                                await player.queue.put_wait(playable)
                                if rec.get("videoId"):
                                    state.played_ids.add(rec["videoId"])

            if player.queue.is_empty:
                state.current_song = None
                return

        track = player.queue.get()
        state.current_song = track
        state.add_to_history(track)
        state.skip_votes.clear()
        state.stop_votes.clear()
        await player.play(track, volume=int(state.volume * 100))

        # Send Now Playing message with buttons
        channel_id = state.last_channel_id
        if channel_id:
            channel = self.bot.get_channel(channel_id)
            if channel and isinstance(channel, discord.abc.Messageable):
                view = MusicPlayerView(self, channel)

                # Delete old NP message
                if state.last_np_msg_id:
                    try:
                        old_msg = await channel.fetch_message(state.last_np_msg_id)
                        await old_msg.delete()
                    except Exception:
                        pass

                loop_mode = state.loop_mode
                loop_msg = ""
                if loop_mode == 1: loop_msg = "🔂 Loop Current"
                elif loop_mode == 2: loop_msg = "🔁 Loop All"

                is_autoplay = False
                seed_title = None
                if hasattr(track, "extras") and isinstance(track.extras, dict):
                    is_autoplay = track.extras.get("is_autoplay", False)
                    seed_title = track.extras.get("seed_title")
                elif getattr(track, "_recommended", False):
                    is_autoplay = True

                ap_msg = ""
                if is_autoplay:
                    ap_msg = f" 📻 *(Autoplay via {seed_title})*" if seed_title else " 📻 *(Autoplay)*"

                msg = await channel.send(f"Now playing: **{track.title}**{ap_msg} {loop_msg}", view=view)
                state.last_np_msg_id = msg.id

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: wavelink.TrackEndEventPayload) -> None:
        player = payload.player
        if not player or not player.guild:
            return

        guild_id = player.guild.id
        ended_track = payload.track
        state = self.states.get_or_create(guild_id)
        loop_mode = state.loop_mode

        if loop_mode == 1 and ended_track:
            try:
                player.queue.put_at(0, ended_track)
            except Exception:
                await player.queue.put_wait(ended_track)
        elif loop_mode == 2 and ended_track:
            await player.queue.put_wait(ended_track)

        await self._start_next(guild_id, player)

    @commands.command(name="join", aliases=["j"])
    @ensure_voice()
    async def play_join(self, ctx: commands.Context) -> None:
        if not isinstance(ctx.author, discord.Member) or not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.send("You need to be in a voice channel to use this command.")
            return

        player = ctx.voice_client
        channel = ctx.author.voice.channel

        if isinstance(player, wavelink.Player):
            await player.move_to(channel)
        else:
            await channel.connect(cls=wavelink.Player, self_deaf=True)

        await ctx.send(f"Joined {channel}")

    @commands.command(name="leave", aliases=["l", "dc"])
    @ensure_voice()
    async def play_leave(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if isinstance(player, wavelink.Player):
            await player.disconnect()
            if ctx.guild:
                state = self.states.remove(ctx.guild.id)
                if state:
                    await state.cleanup_message(self.bot)

            await ctx.send("Left the channel")
            return

        await ctx.send("I am not in a voice channel!")

    @commands.command(name="play", aliases=["p"])
    @ensure_voice()
    async def play(self, ctx: commands.Context, *, query: str) -> None:
        if not ctx.guild:
            return

        state = self.states.get_or_create(ctx.guild.id)
        state.last_channel_id = ctx.channel.id
        player = await self._ensure_player(ctx)

        if "spotify.com" in query or "spotify:" in query:
            await ctx.send("Spotify link detected. Fetching tracks...")
            queries: List[str] = []
            spotify_error: Optional[str] = None
            try:
                queries = await self._spotify_to_queries(query)
            except Exception as e:
                spotify_error = str(e)

            if not queries:
                fallback_queries = await spotify_public_queries(query)
                if fallback_queries:
                    queries = fallback_queries
                    if len(fallback_queries) == 1:
                        await ctx.send("Spotify API tidak tersedia, pakai fallback publik untuk track tunggal.")
                    else:
                        await ctx.send(
                            f"Spotify API tidak tersedia, pakai fallback publik playlist/album ({len(fallback_queries)} track ditemukan)."
                        )
                elif spotify_error:
                    await ctx.send(f"Error fetching Spotify data: {spotify_error}")
                    return
                elif not self.sp:
                    await ctx.send(
                        "Spotify credentials tidak ditemukan, dan fallback publik tidak bisa membaca link Spotify ini."
                    )
                    return

            if not queries:
                await ctx.send("No tracks found in Spotify link.")
                return

            await ctx.send(f"Found {len(queries)} tracks. Resolving and adding to queue...")

            # Concurrent Spotify Loading
            sem = asyncio.Semaphore(3)
            added_count = 0

            async def fetch_and_queue(search_query: str) -> None:
                nonlocal added_count
                async with sem:
                    track = await self._search_single_track(search_query)
                    if track:
                        try:
                            track.extras = {"requester_id": ctx.author.id}
                        except Exception:
                            pass
                        await player.queue.put_wait(track)
                        if ctx.guild:
                            st = self.states.get_or_create(ctx.guild.id)
                            st.add_to_history(track)
                        added_count += 1

            # Resolve first track separately to start playing immediately
            first_track = await self._search_single_track(queries[0])
            if first_track:
                try:
                    first_track.extras = {"requester_id": ctx.author.id}
                except Exception:
                    pass
                await player.queue.put_wait(first_track)
                if ctx.guild:
                    st = self.states.get_or_create(ctx.guild.id)
                    st.add_to_history(first_track)
                added_count += 1
                await self._start_next(ctx.guild.id, player)

            if len(queries) > 1:
                tasks = [fetch_and_queue(sq) for sq in queries[1:]]
                await asyncio.gather(*tasks)

            await ctx.send(f"✅ Finished adding all {added_count} Spotify tracks to queue.")
            return

        await ctx.send(f"Searching for **{query}**...")
        result = await wavelink.Playable.search(query if self._is_url(query) else f"ytsearch:{query}")

        if not result:
            await ctx.send("No songs found.")
            return

        if isinstance(result, wavelink.Playlist):
            for track in result.tracks:
                try:
                    track.extras = {"requester_id": ctx.author.id}
                except Exception:
                    pass
                await player.queue.put_wait(track)
                if ctx.guild:
                    st = self.states.get_or_create(ctx.guild.id)
                    st.add_to_history(track)

            await ctx.send(f"Added playlist **{result.name}** with **{len(result.tracks)}** songs.")
        else:
            track = result[0]
            try:
                track.extras = {"requester_id": ctx.author.id}
            except Exception:
                pass
            await player.queue.put_wait(track)
            if ctx.guild:
                st = self.states.get_or_create(ctx.guild.id)
                st.add_to_history(track)
            await ctx.send(f"Added to queue: **{track.title}**")

        await self._start_next(ctx.guild.id, player)

    @commands.command(name="pause", aliases=["ps"])
    @ensure_voice()
    async def pause(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if isinstance(player, wavelink.Player) and player.playing:
            await player.pause(True)
            await ctx.send("Paused ⏸️")

    @commands.command(name="resume", aliases=["res"])
    @ensure_voice()
    async def resume(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if isinstance(player, wavelink.Player) and player.paused:
            await player.pause(False)
            await ctx.send("Resumed ▶️")

    @commands.command(name="loop", aliases=["lp"])
    @ensure_voice()
    async def loop(self, ctx: commands.Context, mode: Optional[str] = None) -> None:
        if not ctx.guild:
            return

        state = self.states.get_or_create(ctx.guild.id)
        current_state = state.loop_mode

        if mode:
            mode = mode.lower()
            if mode == "all":
                new_state = 2
            elif mode in ["current", "song", "one"]:
                new_state = 1
            elif mode in ["off", "none", "disable"]:
                new_state = 0
            else:
                await ctx.send("Invalid loop mode. Use `all`, `current`, or `off`.")
                return
        else:
            new_state = (current_state + 1) % 3

        state.loop_mode = new_state
        msg = "Loop disabled ➡️"
        if new_state == 1:
            msg = "Looping **Current Song** 🔂"
        elif new_state == 2:
            msg = "Looping **Queue** 🔁"
        await ctx.send(msg)

    @commands.command(name="autoplay", aliases=["ap"])
    @ensure_voice()
    async def autoplay(self, ctx: commands.Context, mode: Optional[str] = None) -> None:
        if not ctx.guild:
            return

        state = self.states.get_or_create(ctx.guild.id)
        if mode:
            mode = mode.lower()
            if mode in ["on", "enable", "true", "1"]:
                state.autoplay = True
            elif mode in ["off", "disable", "false", "0"]:
                state.autoplay = False
            else:
                await ctx.send("Gunakan `!autoplay on` atau `!autoplay off`.")
                return
        else:
            state.autoplay = not state.autoplay

        player = ctx.voice_client
        if isinstance(player, wavelink.Player):
            try:
                player.autoplay = (
                    wavelink.AutoPlayMode.enabled if state.autoplay else wavelink.AutoPlayMode.disabled
                )
            except Exception:
                pass

        status_str = "diaktifkan 📻" if state.autoplay else "dinonaktifkan ⏹️"
        msg = f"Autoplay **{status_str}**. "
        if state.autoplay:
            msg += "Lagu rekomendasi akan otomatis diputar saat antrean habis."
        else:
            msg += "Pemutaran akan berhenti saat antrean habis."
        await ctx.send(msg)

    @commands.command(name="stop", aliases=["st"])
    @ensure_voice()
    async def stop(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player):
            await ctx.send("Not connected to a voice channel.")
            return

        if not ctx.guild:
            return

        guild_id = ctx.guild.id
        state = self.states.get_or_create(guild_id)
        current = state.current_song

        can_stop = False
        if self._requester_from_track(current) == ctx.author.id:
            can_stop = True
        elif isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
            can_stop = True

        if not can_stop:
            if ctx.author.id in state.stop_votes:
                await ctx.send("You have already voted to stop.")
                return

            state.stop_votes.add(ctx.author.id)
            votes_needed = 3
            current_votes = len(state.stop_votes)
            if current_votes < votes_needed:
                await ctx.send(f"🗳️ Vote to **stop** registered. [{current_votes}/{votes_needed}]")
                return

        player.queue.clear()
        await player.skip()
        state.current_song = None
        state.loop_mode = 0
        state.skip_votes.clear()
        state.stop_votes.clear()
        await state.cleanup_message(self.bot)
        await ctx.send("⏹️ Stopped and cleared queue.")

    @commands.command(name="skip", aliases=["s", "next"])
    @ensure_voice()
    async def skip(self, ctx: commands.Context, index: Optional[int] = None) -> None:
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player) or not (player.playing or player.paused):
            await ctx.send("Nothing is playing.")
            return

        if not ctx.guild:
            return

        guild_id = ctx.guild.id
        state = self.states.get_or_create(guild_id)
        current = state.current_song

        can_skip = False
        if self._requester_from_track(current) == ctx.author.id:
            can_skip = True
        elif isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
            can_skip = True

        if not can_skip:
            if ctx.author.id in state.skip_votes:
                await ctx.send("You have already voted to skip.")
                return

            state.skip_votes.add(ctx.author.id)
            votes_needed = 3
            current_votes = len(state.skip_votes)
            if current_votes < votes_needed:
                await ctx.send(f"🗳️ Vote to **skip** registered. [{current_votes}/{votes_needed}]")
                return

        if index is not None:
            queue_items = list(player.queue)
            if not queue_items:
                await ctx.send("Queue is empty, cannot skip to specific index.")
                return
            if index < 1 or index > len(queue_items):
                await ctx.send(f"Invalid index. Please provide a number between 1 and {len(queue_items)}.")
                return

            target = queue_items.pop(index - 1)
            player.queue.clear()
            await player.queue.put_wait(target)
            for item in queue_items:
                await player.queue.put_wait(item)
            await ctx.send(f"⏭️ Skipping to **{target.title}**...")

        await player.skip()
        await ctx.send("⏭️ Skipped song.")

    @commands.command(name="remove", aliases=["r", "rm"])
    @ensure_voice()
    async def remove_from_queue(self, ctx: commands.Context, *, target: str) -> None:
        """Remove queue item(s). Supports compatibility syntax like `!r cl 10`."""
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player):
            await ctx.send("Queue is empty.")
            return

        queue_items = list(player.queue)
        if not queue_items:
            await ctx.send("Queue is empty.")
            return

        tokens = target.strip().split()
        if not tokens:
            await ctx.send("Usage: `!remove <index>` or `!remove clear [index]`.")
            return

        first = tokens[0].lower()

        if first in {"cl", "clear", "clean"}:
            if len(tokens) == 1:
                removed_count = len(queue_items)
                player.queue.clear()
                await ctx.send(f"🧹 Cleared queue ({removed_count} song(s)).")
                return

            if not tokens[1].isdigit():
                await ctx.send("Invalid index. Use a number after `clear`.")
                return

            index = int(tokens[1])
        else:
            if not first.isdigit():
                await ctx.send("Invalid syntax. Use `!remove <index>` or `!remove clear [index]`.")
                return
            index = int(first)

        if index < 1 or index > len(queue_items):
            await ctx.send(f"Invalid index. Please provide a number between 1 and {len(queue_items)}.")
            return

        removed = queue_items.pop(index - 1)
        player.queue.clear()
        for item in queue_items:
            await player.queue.put_wait(item)

        await ctx.send(f"🗑️ Removed from queue: **{removed.title}**")

    @commands.command(name="clear", aliases=["cq", "clearqueue"])
    @ensure_voice()
    async def clear_queue(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player):
            await ctx.send("Queue is already empty.")
            return

        queue_items = list(player.queue)
        if not queue_items:
            await ctx.send("Queue is already empty.")
            return

        removed_count = len(queue_items)
        player.queue.clear()
        await ctx.send(f"🧹 Cleared queue ({removed_count} song(s)).")

    @commands.command(name="queue", aliases=["q"])
    @ensure_voice()
    async def queue(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player):
            await ctx.send("Queue is empty.")
            return

        queue_items = list(player.queue)
        if not queue_items:
            await ctx.send("Queue is empty.")
            return

        max_lines = 10
        queue_str = "\n".join([f"{i + 1}. {item.title}" for i, item in enumerate(queue_items[:max_lines])])
        if len(queue_items) > max_lines:
            queue_str += f"\n... and {len(queue_items) - max_lines} more."

        await ctx.send(f"**Current Queue ({len(queue_items)} songs):**\n{queue_str}")

    @commands.command(name="volume", aliases=["v", "vol"])
    @ensure_voice()
    async def volume(self, ctx: commands.Context, volume: int) -> None:
        if volume < 0 or volume > 100:
            await ctx.send("Volume must be between 0 and 100.")
            return

        player = ctx.voice_client
        if not isinstance(player, wavelink.Player):
            await ctx.send("Not connected to a voice channel.")
            return

        if not ctx.guild:
            return

        state = self.states.get_or_create(ctx.guild.id)
        state.volume = volume / 100
        await player.set_volume(volume)
        await ctx.send(f"🔊 Volume set to **{volume}%**")

    @commands.command(name="nowplaying", aliases=["np", "current"])
    @ensure_voice()
    async def now_playing(self, ctx: commands.Context) -> None:
        player = ctx.voice_client
        if not isinstance(player, wavelink.Player) or not player.current:
            await ctx.send("Nothing is currently playing.")
            return

        track = player.current
        position_ms = max(0, player.position)
        duration_ms = track.length or 0

        if duration_ms > 0:
            progress = min(position_ms / duration_ms, 1.0)
            bar_len = 20
            filled = int(progress * bar_len)
            bar = "▬" * filled + "🔘" + "▬" * (bar_len - filled)
            current_str = str(datetime.timedelta(seconds=position_ms // 1000))
            total_str = str(datetime.timedelta(seconds=duration_ms // 1000))
            time_str = f"{current_str} / {total_str}"
        else:
            bar = "🔘" + "▬" * 20
            current_str = str(datetime.timedelta(seconds=position_ms // 1000))
            time_str = f"{current_str} / Live"

        embed = discord.Embed(
            title="Now Playing 🎵",
            description=f"[{track.title}]({track.uri or ''})",
            color=discord.Color.blue(),
        )
        if track.artwork:
            embed.set_thumbnail(url=track.artwork)

        embed.add_field(name="Progress", value=f"`{time_str}`\n`{bar}`", inline=False)
        requester_id = self._requester_from_track(track)
        requester = ctx.guild.get_member(requester_id) if ctx.guild and requester_id else None
        req_name = requester.display_name if requester else "Unknown"
        embed.set_footer(
            text=f"Requested by {req_name}",
            icon_url=requester.display_avatar.url if requester else None,
        )
        await ctx.send(embed=embed)

    @commands.command(name="lyrics", aliases=["ly", "lirik"])
    async def lyrics(self, ctx: commands.Context, *, query: Optional[str] = None) -> None:
        player = ctx.voice_client
        title = query
        if not title and isinstance(player, wavelink.Player) and player.current:
            title = player.current.title
        if not title:
            await ctx.send("Usage: `!lyrics <judul lagu>` or play something first.")
            return

        async with ctx.typing():
            item = await search_lyrics(title)
        if not item:
            await ctx.send(f"❌ Lirik tidak ditemukan untuk **{title}**.")
            return

        chunks = split_chunks(item["plainLyrics"])
        head = discord.Embed(
            title=f"🎤 {item.get('trackName') or title}",
            description=f"**{item.get('artistName') or 'Unknown'}**\n\n{chunks[0]}",
            color=discord.Color.blurple(),
        )
        head.set_footer(text="Source: lrclib.net")
        await ctx.send(embed=head)
        for chunk in chunks[1:]:
            await ctx.send(embed=discord.Embed(description=chunk, color=discord.Color.blurple()))


class MusicPlayerView(discord.ui.View):
    def __init__(self, cog: MusicLavalink, channel: discord.abc.Messageable):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild = getattr(channel, 'guild', None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("You need to be in a voice channel to use this button.", ephemeral=True)
            return False
        if not interaction.guild:
            return False
        vc = interaction.guild.voice_client
        vc_channel = getattr(vc, "channel", None)
        if vc and vc_channel and interaction.user.voice.channel != vc_channel:
            await interaction.response.send_message("You need to be in the same voice channel as the bot to use this button.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="⏯️ Pause/Resume", style=discord.ButtonStyle.primary, custom_id="lavalink_pause_resume")
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        player: wavelink.Player = interaction.guild.voice_client  # type: ignore
        if not player or not player.current:
            await interaction.response.send_message("Nothing is playing!", ephemeral=True)
            return
        
        if player.paused:
            await player.pause(False)
            await interaction.response.send_message("▶️ Resumed", ephemeral=True)
        else:
            await player.pause(True)
            await interaction.response.send_message("⏸️ Paused", ephemeral=True)

    @discord.ui.button(label="⏭️ Skip", style=discord.ButtonStyle.secondary, custom_id="lavalink_skip")
    async def skip_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        player: wavelink.Player = interaction.guild.voice_client  # type: ignore
        if not player or not player.current:
            await interaction.response.send_message("Nothing to skip", ephemeral=True)
            return
            
        await player.skip()
        await interaction.response.send_message("⏭️ Skipped")

    @discord.ui.button(label="🔁 Loop", style=discord.ButtonStyle.success, custom_id="lavalink_loop")
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        guild_id = interaction.guild.id
        state = self.cog.states.get_or_create(guild_id)
        current_state = state.loop_mode
        new_state = (current_state + 1) % 3
        state.loop_mode = new_state
        msg = "Loop disabled ➡️"
        if new_state == 1:
            msg = "Looping **Current Song** 🔂"
        elif new_state == 2:
            msg = "Looping **Queue** 🔁"
        await interaction.response.send_message(msg, ephemeral=True)

    @discord.ui.button(label="⏹️ Stop", style=discord.ButtonStyle.danger, custom_id="lavalink_stop")
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        player: wavelink.Player = interaction.guild.voice_client  # type: ignore
        if not player:
            await interaction.response.send_message("Not connected", ephemeral=True)
            return
            
        guild_id = interaction.guild.id
        state = self.cog.states.get_or_create(guild_id)
        player.queue.clear()
        await player.skip()
        state.current_song = None
        state.loop_mode = 0
        state.skip_votes.clear()
        state.stop_votes.clear()
        await state.cleanup_message(self.cog.bot)
        await interaction.response.send_message("⏹️ Stopped and queue cleared")

    @discord.ui.button(label="📜 Queue", style=discord.ButtonStyle.secondary, custom_id="lavalink_queue")
    async def queue_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        player: wavelink.Player = interaction.guild.voice_client  # type: ignore
        if not player or player.queue.is_empty:
            await interaction.response.send_message("Queue is empty.", ephemeral=True)
            return
            
        queue_items = list(player.queue)
        max_lines = 10
        queue_str = "\n".join([f"{i+1}. {item.title}" for i, item in enumerate(queue_items[:max_lines])])
        if len(queue_items) > max_lines:
            queue_str += f"\n... and {len(queue_items) - max_lines} more."
        await interaction.response.send_message(f"**Current Queue ({len(queue_items)} songs):**\n{queue_str}", ephemeral=True)

    @discord.ui.button(label="📻 Autoplay", style=discord.ButtonStyle.secondary, custom_id="lavalink_autoplay", row=1)
    async def autoplay_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.guild:
            return
        state = self.cog.states.get_or_create(interaction.guild.id)
        state.autoplay = not state.autoplay
        player = interaction.guild.voice_client
        if isinstance(player, wavelink.Player):
            try:
                player.autoplay = (
                    wavelink.AutoPlayMode.enabled if state.autoplay else wavelink.AutoPlayMode.disabled
                )
            except Exception:
                pass
        status_text = "diaktifkan 📻" if state.autoplay else "dinonaktifkan ⏹️"
        button.style = discord.ButtonStyle.success if state.autoplay else discord.ButtonStyle.secondary
        await interaction.response.send_message(f"Autoplay {status_text}", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MusicLavalink(bot))
