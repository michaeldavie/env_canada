import asyncio
import logging
from datetime import timedelta
from io import BytesIO

import voluptuous as vol
from aiohttp import ClientTimeout
from aiohttp.client_exceptions import ClientError
from PIL import Image, ImageDraw

from .ec_cache import Cache
from .ec_geomet import ATTRIBUTION, geomet_url, get_layer_dimension
from .ec_geomet import compute_bounding_box as _compute_bounding_box
from .ec_geomet import get_resource as _get_resource
from .ec_legend import generate_legend, load_font
from .ec_validate import coordinates

LOG = logging.getLogger(__name__)

__all__ = ["ECMap"]

# Anything that means "this request didn't come back" and may well work on
# the next poll: connection failures, but also the HTTP error statuses
# ClientSession(raise_for_status=True) turns into ClientResponseError, and
# timeouts, which aiohttp raises as a bare TimeoutError. A single frame
# hitting one of these should be skipped, not abort the whole loop.
FETCH_ERRORS = (ClientError, TimeoutError)

# How long a rendered frame stays cached. A frame whose radar layer came
# back fine never changes, so it's held for the whole time it can remain in
# a loop. One rendered without its layer - a skipped frame - is held only
# briefly, so the next poll retries it instead of leaving a basemap-only
# hole in the animation for hours after the server has recovered.
FRAME_CACHE_TIME = timedelta(minutes=200)
MISSING_FRAME_CACHE_TIME = timedelta(minutes=2)

# Natural Resources Canada

basemap_url = "https://maps.geogratis.gc.ca/wms/CBMT"

# The basemap server is fast most of the time and very slow some of it:
# identical requests have taken from 2 s to nearly 2 minutes. It keeps the
# limit it always had, aiohttp's default, rather than the library-wide 10 s,
# which would lose it on a slow day. A basemap is cached for a week once
# fetched, so the wait is rare.
BASEMAP_TIMEOUT = ClientTimeout(total=300, sock_connect=30)
basemap_params = {
    "service": "wms",
    "version": "1.3.0",
    "request": "GetMap",
    "layers": "CBMT",
    "styles": "",
    "CRS": "epsg:4326",
    "format": "image/png",
}


# Environment Canada

# Common WMS layers available from Environment Canada

wms_layers = {
    "rain": "RADAR_1KM_RRAI",
    "snow": "RADAR_1KM_RSNO",
    "precip_type": "Radar_1km_SfcPrecipType",
}

# ECMap options that only some layers support. ECMap accepts them for every
# layer but ignores them where they don't apply, rather than rejecting them,
# because `layer` can be reassigned at runtime (Home Assistant does this).
# precip_type is categorical (rain/snow/mixed), so it supports none:
# - colors: it has a single WMS style, with no 8/14-colour variants.
# - interpolation: GeoMet rejects it with a ServiceExceptionReport
#   ("Resampling not supported for this layer"), which would blank every frame.
# - future_minutes: there is no extrapolation (nowcast) layer for it.
layer_options = {
    "rain": frozenset({"colors", "interpolation", "future_minutes"}),
    "snow": frozenset({"colors", "interpolation", "future_minutes"}),
    "precip_type": frozenset(),
}

# Radar extrapolation (nowcast) counterparts, used to extend a loop into the
# future when the layer supports future_minutes. Styles are identical to the
# observed layer above, so no separate entry is needed in wms_style_prefixes.
wms_layers_extrapolation = {
    "rain": "Radar_1km_RainPrecipRate-Extrapolation",
    "snow": "Radar_1km_SnowPrecipRate-Extrapolation",
}

# Name prefix used to build the WMS STYLES value for layers that support
# colors, e.g. "Radar-Rain_8colors".
wms_style_prefixes = {
    "rain": "Radar-Rain",
    "snow": "Radar-Snow",
}


map_params = {
    "service": "WMS",
    "version": "1.3.0",
    "request": "GetMap",
    "crs": "EPSG:4326",
    "format": "image/png",
    "transparent": "true",
}
image_interval = timedelta(minutes=6)

timestamp_label = {
    "rain": {"english": "Rain", "french": "Pluie"},
    "snow": {"english": "Snow", "french": "Neige"},
    "precip_type": {"english": "Precipitation", "french": "Précipitation"},
}


class ECMap:
    def __init__(self, **kwargs):
        """Initialize the map object."""

        init_schema = vol.Schema(
            {
                vol.Required("coordinates"): coordinates,
                vol.Required("radius", default=200): vol.All(int, vol.Range(min=10)),
                vol.Required("width", default=800): vol.All(int, vol.Range(min=10)),
                vol.Required("height", default=800): vol.All(int, vol.Range(min=10)),
                vol.Required("legend", default=True): bool,
                vol.Required("timestamp", default=True): bool,
                vol.Required("layer_opacity", default=65): vol.All(
                    int, vol.Range(0, 100)
                ),
                vol.Required("layer", default="rain"): vol.In(wms_layers.keys()),
                vol.Required("colors", default=14): vol.In([8, 14]),
                vol.Optional("language", default="english"): vol.In(
                    ["english", "french"]
                ),
                vol.Required("fps", default=5): vol.All(int, vol.Range(1, 30)),
                vol.Required("loop_minutes", default=0): vol.All(int, vol.Range(min=0)),
                vol.Required("interpolation", default=False): bool,
                vol.Required("webp", default=False): bool,
                vol.Required("future_minutes", default=0): vol.All(
                    int, vol.Range(min=0)
                ),
            }
        )

        kwargs = init_schema(kwargs)
        self.language = kwargs["language"]
        self.metadata = {"attribution": ATTRIBUTION[self.language]}

        # Get layer
        self.layer = kwargs["layer"]
        self.colors = kwargs["colors"]

        # Get map parameters
        self.image = None
        self.width = kwargs["width"]
        self.height = kwargs["height"]
        self.bbox = _compute_bounding_box(kwargs["radius"], *kwargs["coordinates"])
        self.map_params = {
            "bbox": ",".join([str(coord) for coord in self.bbox]),
            "width": self.width,
            "height": self.height,
        }
        self.layer_opacity = kwargs["layer_opacity"]

        # Get overlay parameters
        self.show_legend = kwargs["legend"]
        self.show_timestamp = kwargs["timestamp"]

        # Get animation parameters
        self.fps = kwargs["fps"]
        # 0 means use the full range of images the WMS server reports
        self.loop_minutes = kwargs["loop_minutes"]
        self.webp = kwargs["webp"]

        # Smooths the WMS-rendered radar layer instead of leaving it pixelated
        self.interpolation = kwargs["interpolation"]

        # How far past "now" to extend get_loop() using the radar
        # extrapolation (nowcast) layer, if one exists for self.layer.
        self.future_minutes = kwargs["future_minutes"]
        self._future_boundary = None
        self._reference_time = None
        self._observed_end = None

        self.timestamp = None

        # Frame spacing, replaced by whatever the layer's time dimension
        # actually advertises once GetCapabilities has been read.
        self._image_interval = image_interval

    @property
    def layer(self) -> str:
        """The layer drawn: "rain", "snow" or "precip_type"."""
        return self._layer

    @layer.setter
    def layer(self, value: str) -> None:
        # Home Assistant switches layers by assigning to this attribute, so
        # everything derived from the layer is worked out here rather than
        # once in __init__.
        if value not in wms_layers:
            raise ValueError(f"layer must be one of: {', '.join(wms_layers)}")
        self._layer = value
        self._future_layer = (
            wms_layers_extrapolation[value]
            if self._supports("future_minutes")
            else None
        )

    def _supports(self, option: str) -> bool:
        """Whether `option` applies to the current layer (see layer_options)."""
        return option in layer_options[self._layer]

    def _get_cache_prefix(self):
        """Generate a location-specific cache prefix based on bounding box."""
        return f"{self.bbox[0]:.3f},{self.bbox[1]:.3f},{self.bbox[2]:.3f},{self.bbox[3]:.3f}"

    def clear_cache(self) -> int:
        """Clear all cached data for this map location.

        This clears:
        - Basemap image
        - Layer images
        - Legend images
        - Composite images
        - Capabilities data for the current layer

        Returns:
            Number of cache entries cleared.
        """
        prefix = self._get_cache_prefix()
        count = Cache.clear(prefix)
        count += Cache.clear(f"capabilities-{wms_layers[self.layer]}")
        if self._future_layer:
            count += Cache.clear(f"capabilities-{self._future_layer}")
        return count

    async def _get_basemap(self):
        """Fetch the background map image, or None if it can't be had."""
        basemap_cache_key = f"{self._get_cache_prefix()}-basemap"
        if base_bytes := Cache.get(basemap_cache_key):
            return base_bytes

        # A fresh dict: the module-level one is shared by every ECMap, and
        # updating it in place let two maps fetching at once send each
        # other's bounding box.
        params = {**basemap_params, **self.map_params}
        try:
            base_bytes = await _get_resource(
                basemap_url, params, timeout=BASEMAP_TIMEOUT
            )
        except FETCH_ERRORS as e:
            LOG.warning("Map from %s could not be retrieved: %s", basemap_url, e)
            return None

        # A WMS error comes back as XML under HTTP 200. Cached as if it were
        # the map, it would fail every frame for the week it is kept.
        try:
            Image.open(BytesIO(base_bytes)).load()
        except OSError:
            LOG.warning("Map from %s is not a usable image", basemap_url)
            return None

        return Cache.add(basemap_cache_key, base_bytes, timedelta(days=7))

    def _generate_legend(self) -> Image.Image | None:
        """Generate a horizontal legend image for the current layer."""
        try:
            return generate_legend(self.layer, self.language, self.width, self.colors)
        except ValueError:
            return None

    async def _get_layer_dimension(self, layer_name, dimension="time"):
        """Fetch a WMS layer's dimension range (and default value) from
        GetCapabilities. Returns (start, end, default) or None if the layer
        or dimension doesn't exist.

        The start is the dimension's `effective_start`, not the value as
        advertised: a cached capabilities response can describe a window
        that has since slid forward, and its `start` is then a time the
        server will refuse."""

        result = await get_layer_dimension(layer_name, dimension, fetch=_get_resource)
        if result is None:
            return None
        if dimension == "time" and result.step:
            self._image_interval = result.step
        return result.effective_start, result.end, result.default

    async def _get_dimensions(self):
        """Get the time range of currently observed images for the layer.

        Resets any future-extension state from a previous get_loop() call,
        so get_latest_frame() always returns a real observation rather than
        a leftover forecast frame.
        """
        self._future_boundary = None
        self._reference_time = None
        self._observed_end = None

        result = await self._get_layer_dimension(wms_layers[self.layer])
        if result is None:
            return None
        start, end, _ = result
        self.timestamp = end.isoformat()
        return (start, end)

    async def _extend_into_future(self, end):
        """Extend `end` using the radar extrapolation layer, if
        future_minutes is set and one exists for self.layer. Pins
        self._future_boundary/_reference_time/_observed_end for
        _resolve_layer to use while building the frames for this loop."""

        self._observed_end = end

        if not (self.future_minutes and self._future_layer):
            return end

        future = await self._get_layer_dimension(self._future_layer, "time")
        if not future:
            LOG.warning(
                "Extrapolation layer %s has no data; future_minutes ignored",
                self._future_layer,
            )
            return end
        future_start, future_end, _ = future

        # Pin all forecast frames to a single model run so the loop doesn't
        # jitter between runs as "now" advances mid-build.
        reference = await self._get_layer_dimension(
            self._future_layer, "reference_time"
        )
        self._future_boundary = future_start
        self._reference_time = reference[2] if reference else None

        # Same grid-alignment concern as loop_minutes above, but stepping
        # forward from "end" (now) instead of back.
        steps_forward = timedelta(minutes=self.future_minutes) // self._image_interval
        return min(future_end, end + steps_forward * self._image_interval)

    def _resolve_layer(self, frame_time):
        """Return (wms_layer_name, is_future, query_time) for a frame's
        nominal position in the loop.

        The observed and extrapolation layers refresh on independent
        schedules, so the extrapolation layer's data window can open
        either before or after "now" depending on where its model run
        cycle happens to be. If frame_time falls after the observed
        layer's last frame but before the extrapolation layer's own data
        starts, neither layer actually has data for that exact instant -
        query_time is clamped to the earliest the extrapolation layer has,
        instead of requesting a time that would 404/error out."""
        if self._future_boundary is not None and frame_time >= self._future_boundary:
            return self._future_layer, True, frame_time
        if self._observed_end is not None and frame_time > self._observed_end:
            return self._future_layer, True, self._future_boundary
        return wms_layers[self.layer], False, frame_time

    async def _get_layer_image(self, frame_time):
        """Fetch image for the layer at a specific time."""
        layer_name, is_future, query_time = self._resolve_layer(frame_time)
        time = query_time.strftime("%Y-%m-%dT%H:%M:00Z")
        layer_cache_key = (
            f"{self._get_cache_prefix()}-layer-{layer_name}-{self.colors}"
            f"-{self.interpolation}-{self.webp}-{time}"
        )

        if img := Cache.get(layer_cache_key):
            return img

        params = dict(
            **map_params,
            **self.map_params,
            layers=layer_name,
            time=time,
        )
        if self._supports("colors"):
            params["styles"] = f"{wms_style_prefixes[self.layer]}_{self.colors}colors"
        if is_future and self._reference_time:
            params["dim_reference_time"] = self._reference_time
        if self.interpolation and self._supports("interpolation"):
            params["interpolation"] = "true"
        if self.webp:
            params["format"] = "image/webp"

        try:
            layer_bytes = await _get_resource(geomet_url, params)
        except FETCH_ERRORS as e:
            LOG.warning(
                "Layer %s at %s could not be retrieved: %s", layer_name, time, e
            )
            return None

        # A time the server won't serve comes back as a
        # ServiceExceptionReport (XML, HTTP 200) rather than an image or an
        # error status, so it has to be detected from the body. The known
        # causes are all requests for a time outside what the layer holds -
        # a window that slid since its capabilities were read, a time
        # off the dimension's own step grid, or the seam between the
        # observed and extrapolation layers - and each is guarded against
        # elsewhere; this is the backstop for whatever gets through.
        #
        # load() rather than a bare open(): open() only reads the header,
        # so a truncated image passes it and raises OSError later, inside
        # the executor where it aborts the whole loop. UnidentifiedImageError
        # is itself an OSError, so one except covers both.
        try:
            Image.open(BytesIO(layer_bytes)).load()
        except OSError:
            LOG.warning("No usable radar data for %s at %s", layer_name, time)
            return None

        return Cache.add(layer_cache_key, layer_bytes, FRAME_CACHE_TIME)

    async def _create_composite_image(self, frame_time, base_bytes):
        """Draw one frame: the layer at `frame_time` over `base_bytes`, the
        basemap, which callers fetch once for all the frames they draw."""

        layer_name, _, _ = self._resolve_layer(frame_time)
        time = frame_time.strftime("%Y-%m-%dT%H:%M:00Z")
        cache_key = (
            f"{self._get_cache_prefix()}-composite-{layer_name}-{self.colors}"
            f"-{self.interpolation}-{self.webp}-{self.language}-{time}"
        )

        if img := Cache.get(cache_key):
            return img

        def _create_image():
            """Contains all the PIL calls; run in another thread."""

            # Start with the basemap if available
            if base_bytes:
                composite = Image.open(BytesIO(base_bytes)).convert("RGBA")
            else:
                # Create a blank image if no basemap
                composite = Image.new(
                    "RGBA", (self.width, self.height), (255, 255, 255, 255)
                )

            # Add the layer with transparency
            if layer_bytes:
                layer_image = Image.open(BytesIO(layer_bytes)).convert("RGBA")

                # Add transparency to layer
                if self.layer_opacity < 100:
                    alpha = round((self.layer_opacity / 100) * 255)
                    layer_copy = layer_image.copy()
                    layer_copy.putalpha(alpha)
                    layer_image.paste(layer_copy, layer_image)

                # Composite the layer onto the image
                composite = Image.alpha_composite(composite, layer_image)

            # Add legend (bottom-centre, solid white background)
            if legend_image:
                lw, lh = legend_image.size
                lx = (self.width - lw) // 2
                ly = self.height - lh
                composite.paste(legend_image, (lx, ly))

            # Add timestamp (top-left)
            if self.show_timestamp:
                layer_text = timestamp_label.get(self.layer, {}).get(
                    self.language, self.layer
                )
                ts_text = f"{layer_text} @ {frame_time.astimezone().strftime('%H:%M')}"
                font = load_font(42)
                bbox = font.getbbox(ts_text)
                pad = 8
                # Size from draw origin (0,pad) to bottom of descenders + pad
                box_w = bbox[2] - bbox[0] + pad * 2
                box_h = bbox[3] + pad * 2
                text_box = Image.new("RGBA", (box_w, box_h), (255, 255, 255, 220))
                box_draw = ImageDraw.Draw(text_box)
                box_draw.text((pad - bbox[0], pad), ts_text, fill=(0, 0, 0), font=font)
                composite.alpha_composite(text_box, (4, 4))

            # Convert frame to PNG (or WebP, if enabled) for return
            img_byte_arr = BytesIO()
            composite.save(img_byte_arr, format="WEBP" if self.webp else "PNG")

            return Cache.add(
                cache_key,
                img_byte_arr.getvalue(),
                # A frame missing either part is redrawn on the next poll.
                FRAME_CACHE_TIME
                if layer_bytes and base_bytes
                else MISSING_FRAME_CACHE_TIME,
            )

        layer_bytes = await self._get_layer_image(frame_time)
        legend_image = self._generate_legend() if self.show_legend else None

        return await asyncio.get_event_loop().run_in_executor(None, _create_image)

    async def get_latest_frame(self):
        """Get the latest image with the specified layer."""
        dimensions = await self._get_dimensions()
        if not dimensions:
            return None

        base_bytes = await self._get_basemap()
        return await self._create_composite_image(dimensions[1], base_bytes)

    async def update(self):
        self.image = await self.get_loop()

    async def get_loop(self, fps=None):
        """Build an animated GIF (or WebP, if enabled) of recent images with the specified layer."""

        if fps is None:
            fps = self.fps

        def create_animation():
            """Assemble animated GIF or WebP."""
            duration = 1000 / fps
            imgs = [
                Image.open(BytesIO(img)).convert("RGBA") for img in composite_frames
            ]
            animation = BytesIO()
            imgs[0].save(
                animation,
                format="WEBP" if self.webp else "GIF",
                save_all=True,
                append_images=imgs[1:],
                duration=duration,
                loop=0,
            )
            return animation.getvalue()

        # Fetched once and shared by every frame: if it fails, one request
        # has failed, rather than one per frame.
        base_bytes = await self._get_basemap()

        # Use the layer to determine the time dimensions
        timespan = await self._get_dimensions()
        if not timespan:
            LOG.error("Cannot retrieve image times.")
            return None

        start, now = timespan
        if self.loop_minutes:
            # loop_minutes isn't guaranteed to be a multiple of the layer's
            # time-grid step (e.g. 65 minutes on a 6-minute grid) - "now"
            # itself is always grid-aligned, so stepping back by whole
            # intervals keeps every subsequent frame on-grid too. A plain
            # `now - timedelta(minutes=loop_minutes)` would shift the whole
            # loop off-grid, and GeoMet rejects every off-grid timestamp.
            steps_back = timedelta(minutes=self.loop_minutes) // self._image_interval
            start = max(start, now - steps_back * self._image_interval)

        # Extend the end of the loop using the extrapolation (nowcast) layer,
        # if future_minutes is set and one exists for self.layer. Anchored to
        # `now`, not the (possibly loop_minutes-truncated) `start`, so a short
        # loop_minutes doesn't eat into the forward-looking portion.
        end = await self._extend_into_future(now)

        tasks = []
        curr = start
        while curr <= end:
            tasks.append(self._create_composite_image(curr, base_bytes))
            curr = curr + self._image_interval
        composite_frames = await asyncio.gather(*tasks)

        # Repeat the last frame 3 times to make it pause at the end
        for _ in range(3):
            composite_frames.append(composite_frames[-1])

        return await asyncio.get_running_loop().run_in_executor(None, create_animation)
