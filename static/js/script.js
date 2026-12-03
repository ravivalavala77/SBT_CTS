/* =========================================================
   USER SEARCH
========================================================= */

async function loadLocations() {
  try {
    const response = await fetch("/api/buses");
    const buses = await response.json();

    const datalist = document.getElementById("locations");
    if (!datalist) return;

    const locations = new Set();

    buses.forEach((bus) => {
      if (bus.start_location) locations.add(bus.start_location);
      if (bus.destination) locations.add(bus.destination);

      (bus.stops || []).forEach((stopName) => {
        if (stopName) locations.add(stopName);
      });
    });

    datalist.innerHTML = "";

    locations.forEach((location) => {
      const option = document.createElement("option");
      option.value = location;
      datalist.appendChild(option);
    });
  } catch (error) {
    console.error("Location loading error:", error);
  }
}

/* =========================================================
   FIND BUS
========================================================= */

async function findBus() {
  const fromElement = document.getElementById("fromLocation");
  const toElement = document.getElementById("toLocation");
  const message = document.getElementById("searchMessage");

  if (!fromElement || !toElement) return;

  const from = fromElement.value.trim();
  const to = toElement.value.trim();

  if (message) message.innerText = "";

  if (!from || !to) {
    if (message) {
      message.innerText = "Please enter both locations.";
    }
    return;
  }

  if (from.toLocaleLowerCase() === to.toLocaleLowerCase()) {
    if (message) {
      message.innerText =
        "Starting location and destination must be different.";
    }
    return;
  }

  try {
    const url =
      "/find_bus?from=" +
      encodeURIComponent(from) +
      "&to=" +
      encodeURIComponent(to);

    const response = await fetch(url, {
      headers: { Accept: "application/json" },
    });

    const result = await response.json();

    if (result.found && result.tracking_url) {
      window.location.href = result.tracking_url;
      return;
    }

    if (message) {
      message.innerText = result.message || "No bus found for this route.";
    }
  } catch (error) {
    console.error("Find bus error:", error);

    if (message) {
      message.innerText = "Unable to search buses right now. Please try again.";
    }
  }
}

/* =========================================================
   TRACKING VARIABLES
========================================================= */

let trackingData = null;
let currentStopIndex = 0;
let busMarker = null;
let routeLine = null;
let traveledRouteLine = null;
let routeOutlineLine = null;
let crowdChart = null;
let trackingTimer = null;
let crowdTimer = null;
let routeCoordinates = [];
let movementIndex = 0;
let simulationStartIndex = 0;
let simulationStartStopIndex = 0;

/* =========================================================
   COMPLETE ROUTE ENDPOINTS
========================================================= */

function normalizePlaceName(value) {
  return String(value || "")
    .trim()
    .toLocaleLowerCase();
}

async function geocodeTrackingEndpoint(locationName) {
  const place = String(locationName || "").trim();
  if (!place) return null;

  try {
    const response = await fetch(
      "https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" +
        encodeURIComponent(place + ", Andhra Pradesh, India"),
      { headers: { Accept: "application/json" } },
    );

    if (!response.ok) return null;

    const results = await response.json();

    if (!Array.isArray(results) || !results.length) return null;

    const latitude = Number(results[0].lat);
    const longitude = Number(results[0].lon);

    if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) {
      return null;
    }

    return {
      name: place,
      latitude,
      longitude,
      order: 0,
    };
  } catch (error) {
    console.warn("Could not locate route endpoint:", place);
    return null;
  }
}

async function ensureTrackingRouteEndpoints(data) {
  const originalStops = Array.isArray(data.stops)
    ? [...data.stops].sort(
        (a, b) => Number(a.order || 0) - Number(b.order || 0),
      )
    : [];

  if (!originalStops.length) return false;

  const startName = String(data.start_location || "").trim();
  const destinationName = String(data.destination || "").trim();

  const isStart = (stop) =>
    normalizePlaceName(stop.name) === normalizePlaceName(startName);

  const isDestination = (stop) =>
    normalizePlaceName(stop.name) === normalizePlaceName(destinationName);

  const matchingStart = originalStops.find(isStart);
  const destinationMatches = originalStops.filter(isDestination);

  const matchingDestination = destinationMatches.length
    ? destinationMatches[destinationMatches.length - 1]
    : null;

  const startStop = matchingStart || (await geocodeTrackingEndpoint(startName));

  const destinationStop =
    matchingDestination || (await geocodeTrackingEndpoint(destinationName));

  if (!startStop || !destinationStop) return false;

  const intermediateStops = originalStops.filter(
    (stop) => !isStart(stop) && !isDestination(stop),
  );

  data.stops = [
    { ...startStop, name: startName, order: 0 },
    ...intermediateStops,
    {
      ...destinationStop,
      name: destinationName,
      order: Number.MAX_SAFE_INTEGER,
    },
  ];

  return true;
}

/* =========================================================
   LOAD TRACKING BUS
========================================================= */

async function loadTrackingBus() {
  if (typeof BUS_ID === "undefined") return;

  try {
    const response = await fetch("/api/bus/" + BUS_ID);
    trackingData = await response.json();

    if (trackingData.error) {
      console.error(trackingData.error);
      return;
    }

    const endpointsReady = await ensureTrackingRouteEndpoints(trackingData);

    if (!endpointsReady) {
      const mapContainer = document.getElementById("map");

      if (mapContainer) {
        mapContainer.textContent =
          "Unable to locate the route start or destination. Add valid stop coordinates for these endpoints and reload tracking.";

        mapContainer.classList.add("route-endpoint-warning");
      }

      return;
    }

    const routeStops = trackingData.stops || [];

    currentStopIndex =
      routeStops.length > 2
        ? 1 + Math.floor(Math.random() * (routeStops.length - 2))
        : 0;

    simulationStartStopIndex = currentStopIndex;
    movementIndex = 0;
    simulationStartIndex = 0;

    await createTrackingMap();

    updateTrackingDisplay();
    startBusSimulation();
    startCrowdSimulation();
  } catch (error) {
    console.error("Tracking error:", error);
  }
}

/* =========================================================
   BUS POPUP
========================================================= */

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function getBusPopupContent() {
  const busNumber =
    trackingData && trackingData.bus_number ? trackingData.bus_number : "Bus";

  const busType =
    trackingData && trackingData.bus_type
      ? trackingData.bus_type === "Special"
        ? "Special Bus"
        : trackingData.bus_type
      : "Bus Type";

  const startLocation =
    trackingData && trackingData.start_location
      ? trackingData.start_location
      : "";

  const destination =
    trackingData && trackingData.destination ? trackingData.destination : "";

  let currentLocation = "Loading...";

  if (trackingData && trackingData.stops && trackingData.stops.length > 0) {
    const currentStop = trackingData.stops[currentStopIndex];

    if (currentStop) {
      currentLocation = currentStop.name;
    }
  }

  return `
        <div style="min-width:210px;text-align:center;">

            <div style="
                font-size:18px;
                font-weight:bold;
                color:#1565c0;
            ">
                🚌 ${escapeHtml(busNumber)}
            </div>

            <div style="
                margin-top:5px;
                font-size:16px;
                font-weight:bold;
            ">
                ${escapeHtml(busType)}
            </div>

            <div style="margin-top:7px;">
                ${escapeHtml(startLocation)} → ${escapeHtml(destination)}
            </div>

            <div style="
                margin-top:8px;
                font-weight:bold;
                color:#333;
            ">
                📍 ${escapeHtml(currentLocation)}
            </div>

        </div>
    `;
}

/* =========================================================
   CREATE TRACKING MAP
========================================================= */

async function createTrackingMap() {
  if (typeof L === "undefined") {
    console.error("Leaflet is not loaded.");
    return;
  }

  const mapElement = document.getElementById("map");
  if (!mapElement) return;

  const stops = trackingData.stops;
  if (!stops || stops.length === 0) return;

  const firstStop = stops[currentStopIndex] || stops[0];

  const map = L.map("map", {
    scrollWheelZoom: true,
    dragging: true,
    touchZoom: true,
    doubleClickZoom: true,
    boxZoom: true,
    keyboard: true,
  }).setView([Number(firstStop.latitude), Number(firstStop.longitude)], 13);

  window.trackingMap = map;

  /* =====================================================
       OPEN STREET MAP
    ====================================================== */

  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: "&copy; OpenStreetMap contributors",
    maxZoom: 19,
  }).addTo(map);

  // Compact key for the two route segments.
  const routeLegend = L.control({ position: "bottomleft" });
  routeLegend.onAdd = function () {
    const legend = L.DomUtil.create("div", "route-legend");

    legend.innerHTML =
      '<div><span class="route-legend-line route-legend-traveled"></span> Traveled route</div>' +
      '<div><span class="route-legend-line route-legend-upcoming"></span> Upcoming route</div>';

    L.DomEvent.disableClickPropagation(legend);

    return legend;
  };

  routeLegend.addTo(map);

  /* =====================================================
       STOP MARKERS
    ====================================================== */

  stops.forEach((stop, index) => {
    const markerKind =
      index === 0
        ? "start"
        : index === stops.length - 1
          ? "destination"
          : "intermediate";

    let markerHtml;
    let markerSize;
    let markerAnchor;
    let stopTitle;

    if (markerKind === "start") {
      markerHtml =
        '<span class="route-start-marker" aria-label="Start point">⚑</span>';

      markerSize = [30, 34];
      markerAnchor = [8, 30];
      stopTitle = "Start point";
    } else if (markerKind === "destination") {
      markerHtml =
        '<span class="route-end-marker" aria-label="Destination">📍</span>';

      markerSize = [30, 36];
      markerAnchor = [15, 34];
      stopTitle = "Destination";
    } else {
      markerHtml = `<span class="stop-map-marker stop-intermediate" aria-label="Stop ${index + 1}"></span>`;

      markerSize = [12, 12];
      markerAnchor = [6, 6];
      stopTitle = `Stop ${index + 1}`;
    }

    const markerIcon = L.divIcon({
      className: "stop-map-icon-wrap",
      html: markerHtml,
      iconSize: markerSize,
      iconAnchor: markerAnchor,
    });

    L.marker([Number(stop.latitude), Number(stop.longitude)], {
      icon: markerIcon,
      keyboard: true,
    })
      .addTo(map)
      .bindPopup(
        `<strong>${stopTitle}</strong><br>${escapeHtml(stop.name || "Unnamed stop")}`,
      );
  });

  /* =====================================================
       BUS MARKER
    ====================================================== */

  const busIcon = L.divIcon({
    className: "bus-map-icon-wrap",
    html: '<span class="bus-map-marker" aria-label="Bus location"><span class="bus-map-glyph">🚌</span></span>',
    iconSize: [38, 38],
    iconAnchor: [19, 19],
  });

  busMarker = L.marker(
    [Number(firstStop.latitude), Number(firstStop.longitude)],
    { icon: busIcon, keyboard: true, zIndexOffset: 1000 },
  )
    .addTo(map)
    .bindPopup(getBusPopupContent());

  busMarker.openPopup();

  /* =====================================================
       ROAD FOLLOWING ROUTE
    ====================================================== */

  await loadRoadRoute(stops, map);

  const selectedStop = stops[currentStopIndex] || stops[0];

  if (routeCoordinates.length && selectedStop) {
    let nearestIndex = 0;
    let nearestDistance = Infinity;

    routeCoordinates.forEach((point, index) => {
      const distance =
        Math.pow(point[0] - Number(selectedStop.latitude), 2) +
        Math.pow(point[1] - Number(selectedStop.longitude), 2);

      if (distance < nearestDistance) {
        nearestDistance = distance;
        nearestIndex = index;
      }
    });

    movementIndex = nearestIndex;
    simulationStartIndex = nearestIndex;

    busMarker.setLatLng(routeCoordinates[movementIndex]);

    updateRouteProgress();
    updateBusDirection(movementIndex);

    busMarker.setPopupContent(getBusPopupContent());

    map.panTo(routeCoordinates[movementIndex]);
  }

  map.invalidateSize();
}

/* =========================================================
   ROAD ROUTE USING OSRM
========================================================= */

async function loadRoadRoute(stops, map) {
  if (!stops || stops.length === 0) return;

  if (stops.length === 1) {
    routeCoordinates = [
      [Number(stops[0].latitude), Number(stops[0].longitude)],
    ];

    map.setView(routeCoordinates[0], 15);
    return;
  }

  const coordinates = stops
    .map((stop) => Number(stop.longitude) + "," + Number(stop.latitude))
    .join(";");

  const url =
    "https://router.project-osrm.org/route/v1/driving/" +
    coordinates +
    "?overview=full&geometries=geojson&steps=false";

  try {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 8000);

    let response;

    try {
      response = await fetch(url, {
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timeoutId);
    }

    const data = await response.json();

    if (
      !response.ok ||
      !data.routes ||
      data.routes.length === 0 ||
      !data.routes[0].geometry ||
      !Array.isArray(data.routes[0].geometry.coordinates)
    ) {
      drawFallbackRoute(stops, map);
      return;
    }

    const geometry = data.routes[0].geometry.coordinates;

    routeCoordinates = geometry
      .map((point) => [Number(point[1]), Number(point[0])])
      .filter(
        (point) => Number.isFinite(point[0]) && Number.isFinite(point[1]),
      );

    if (routeCoordinates.length < 2) {
      drawFallbackRoute(stops, map);
      return;
    }

    drawRouteLayers(map);

    map.fitBounds(routeOutlineLine.getBounds(), {
      padding: [30, 30],
    });
  } catch (error) {
    console.error("OSRM route error:", error);
    drawFallbackRoute(stops, map);
  }
}

/* =========================================================
   TRAVELED / UPCOMING ROUTE LAYERS AND BUS HEADING
========================================================= */

function drawRouteLayers(map) {
  if (!Array.isArray(routeCoordinates) || routeCoordinates.length < 2) {
    return;
  }

  routeOutlineLine = L.polyline(routeCoordinates, {
    color: "#ffffff",
    weight: 10,
    opacity: 0.95,
    lineJoin: "round",
    lineCap: "round",
    interactive: false,
  }).addTo(map);

  routeLine = L.polyline(routeCoordinates, {
    color: "#2563EB",
    weight: 5,
    opacity: 0.98,
    lineJoin: "round",
    lineCap: "round",
    interactive: false,
  }).addTo(map);

  traveledRouteLine = L.polyline([], {
    color: "#14B8A6",
    weight: 5,
    opacity: 1,
    lineJoin: "round",
    lineCap: "round",
    interactive: false,
  }).addTo(map);

  updateRouteProgress();
}

function updateRouteProgress() {
  if (!Array.isArray(routeCoordinates) || !routeCoordinates.length) {
    return;
  }

  const lastIndex = routeCoordinates.length - 1;

  const splitIndex = Math.max(
    0,
    Math.min(Number(movementIndex) || 0, lastIndex),
  );

  if (traveledRouteLine) {
    traveledRouteLine.setLatLngs(routeCoordinates.slice(0, splitIndex + 1));
  }

  if (routeLine) {
    routeLine.setLatLngs(routeCoordinates.slice(splitIndex));
  }
}

function updateBusDirection(index) {
  if (
    !busMarker ||
    !Array.isArray(routeCoordinates) ||
    routeCoordinates.length < 2
  ) {
    return;
  }

  const glyph = busMarker.getElement()?.querySelector(".bus-map-glyph");

  if (!glyph) return;

  const safeIndex = Math.max(
    0,
    Math.min(Number(index) || 0, routeCoordinates.length - 1),
  );

  const from =
    routeCoordinates[
      safeIndex >= routeCoordinates.length - 1 ? safeIndex - 1 : safeIndex
    ];

  const to =
    routeCoordinates[
      safeIndex >= routeCoordinates.length - 1 ? safeIndex : safeIndex + 1
    ];

  if (!from || !to) return;

  const toRadians = (value) => (value * Math.PI) / 180;

  const lat1 = toRadians(from[0]);
  const lat2 = toRadians(to[0]);
  const deltaLng = toRadians(to[1] - from[1]);

  const y = Math.sin(deltaLng) * Math.cos(lat2);

  const x =
    Math.cos(lat1) * Math.sin(lat2) -
    Math.sin(lat1) * Math.cos(lat2) * Math.cos(deltaLng);

  const bearing = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;

  glyph.style.transform = `rotate(${bearing - 90}deg)`;
}

/* =========================================================
   FALLBACK ROUTE
========================================================= */

function drawFallbackRoute(stops, map) {
  routeCoordinates = stops.map((stop) => [
    Number(stop.latitude),
    Number(stop.longitude),
  ]);

  drawRouteLayers(map);

  map.fitBounds(routeOutlineLine.getBounds(), {
    padding: [30, 30],
  });
}

/* =========================================================
   UPDATE TRACKING DISPLAY
========================================================= */

function updateTrackingDisplay() {
  if (!trackingData) return;

  const stops = trackingData.stops || [];
  if (stops.length === 0) return;

  const currentStop = stops[currentStopIndex] || stops[0];
  const nextStop = stops[currentStopIndex + 1] || null;

  const currentLocationElement = document.getElementById("currentLocation");

  if (currentLocationElement) {
    currentLocationElement.innerText = currentStop.name || "Unknown";
  }

  const currentStopElement = document.getElementById("currentStop");

  if (currentStopElement) {
    currentStopElement.innerText = currentStop.name || "Unknown";
  }

  const nextStopElement = document.getElementById("nextStop");

  if (nextStopElement) {
    nextStopElement.innerText = nextStop
      ? nextStop.name || "-"
      : "Reached Destination";
  }

  const nextStopArrivalElement = document.getElementById("nextStopArrival");

  if (nextStopArrivalElement) {
    if (!nextStop) {
      nextStopArrivalElement.innerText = "Arrived";
    } else {
      const targetIndex = findRouteIndexForStop(
        currentStopIndex + 1,
        movementIndex,
      );

      let distanceKm =
        targetIndex >= movementIndex
          ? getRouteDistanceKm(movementIndex, targetIndex)
          : 0;

      if (distanceKm < 0.03) {
        const currentPosition = getCurrentBusPosition();

        distanceKm = currentPosition
          ? haversineKm(currentPosition, [
              Number(nextStop.latitude),
              Number(nextStop.longitude),
            ])
          : 0;
      }

      nextStopArrivalElement.innerText = formatETA(
        estimateMinutes(distanceKm, 0),
      );
    }
  }

  const estimatedArrivalElement =
    document.getElementById("estimatedArrival") ||
    document.getElementById("arrival");

  if (estimatedArrivalElement) {
    const remainingStops = Math.max(stops.length - 1 - currentStopIndex, 0);

    if (remainingStops === 0) {
      estimatedArrivalElement.innerText = "Reached Destination";
    } else {
      const finalIndex = Math.max(routeCoordinates.length - 1, movementIndex);

      let distanceKm = getRouteDistanceKm(movementIndex, finalIndex);

      if (distanceKm < 0.03) {
        const currentPosition = getCurrentBusPosition();
        const finalStop = stops[stops.length - 1];

        distanceKm =
          currentPosition && finalStop
            ? haversineKm(currentPosition, [
                Number(finalStop.latitude),
                Number(finalStop.longitude),
              ])
            : 0;
      }

      estimatedArrivalElement.innerText = formatETA(
        estimateMinutes(distanceKm, remainingStops),
      );
    }
  }

  const trackingStatusElement = document.getElementById("trackingBusStatus");

  if (trackingStatusElement) {
    const statusText = String(trackingData.status || "Unknown");

    trackingStatusElement.textContent = "● " + statusText;

    trackingStatusElement.className =
      statusText.toLowerCase() === "running"
        ? "status-running"
        : "status-stopped";
  }

  const busNumberElement = document.getElementById("busNumber");

  if (busNumberElement) {
    busNumberElement.innerText = trackingData.bus_number || "Bus";
  }

  const busTypeElement = document.getElementById("busType");

  if (busTypeElement) {
    busTypeElement.innerText =
      trackingData.bus_type === "Special"
        ? "Special Bus"
        : trackingData.bus_type || "Regular";
  }

  const routeElement = document.getElementById("busRoute");

  if (routeElement) {
    routeElement.innerText =
      (trackingData.start_location || "") +
      " → " +
      (trackingData.destination || "");
  }

  if (busMarker) {
    busMarker.setPopupContent(getBusPopupContent());
  }
}

/* =========================================================
   BUS MOVEMENT
========================================================= */

function moveBus() {
  if (!busMarker) return;

  if (!routeCoordinates || routeCoordinates.length === 0) {
    return;
  }

  if (movementIndex >= routeCoordinates.length - 1) {
    movementIndex = simulationStartIndex - 1;
    currentStopIndex = simulationStartStopIndex;
  }

  movementIndex++;

  const position = routeCoordinates[movementIndex];

  busMarker.setLatLng(position);

  updateRouteProgress();
  updateBusDirection(movementIndex);

  if (window.trackingMap) {
    window.trackingMap.panTo(position, {
      animate: true,
      duration: 0.8,
    });
  }

  if (trackingData && trackingData.stops && trackingData.stops.length > 0) {
    let nearestIndex = 0;
    let nearestDistance = Infinity;

    trackingData.stops.forEach((stop, index) => {
      if (index < simulationStartStopIndex) return;

      const lat = Number(stop.latitude);
      const lng = Number(stop.longitude);

      const distance =
        Math.pow(position[0] - lat, 2) + Math.pow(position[1] - lng, 2);

      if (distance < nearestDistance) {
        nearestDistance = distance;
        nearestIndex = index;
      }
    });

    currentStopIndex = nearestIndex;
    updateTrackingDisplay();
  }
}

/* =========================================================
   START BUS SIMULATION
========================================================= */

function startBusSimulation() {
  if (trackingTimer) {
    clearInterval(trackingTimer);
  }

  trackingTimer = setInterval(moveBus, 2500);
}

/* =========================================================
   STOP BUS SIMULATION
========================================================= */

function stopBusSimulation() {
  if (trackingTimer) {
    clearInterval(trackingTimer);
    trackingTimer = null;
  }
}

/* =========================================================
   CROWD SIMULATION
========================================================= */

let crowdLevelIndex = 0;

function startCrowdSimulation() {
  if (crowdTimer) {
    clearInterval(crowdTimer);
  }

  crowdLevelIndex = 0;

  updateCrowd();

  crowdTimer = setInterval(updateCrowd, 30000);
}

/* =========================================================
   UPDATE CROWD
========================================================= */

function updateCrowd() {
  const levels = [
    { name: "Low", min: 5, max: 20, className: "low" },
    { name: "Medium", min: 21, max: 45, className: "medium" },
    { name: "High", min: 46, max: 70, className: "high" },
  ];

  const selected = levels[crowdLevelIndex];

  crowdLevelIndex = (crowdLevelIndex + 1) % levels.length;

  const passengers =
    Math.floor(Math.random() * (selected.max - selected.min + 1)) +
    selected.min;

  const crowdElement =
    document.getElementById("crowdLevel") || document.getElementById("crowd");

  if (crowdElement) {
    crowdElement.innerText = selected.name;
    crowdElement.className = "crowd-level " + selected.className;
  }

  const passengerElement =
    document.getElementById("passengerCount") ||
    document.getElementById("crowdCount");

  if (passengerElement) {
    passengerElement.innerText = passengers;
  }

  const canvas = document.getElementById("crowdChart");
  if (!canvas) return;

  if (typeof Chart === "undefined") {
    console.error("Chart.js is not loaded.");
    return;
  }

  const low = selected.name === "Low" ? passengers : 0;
  const medium = selected.name === "Medium" ? passengers : 0;
  const high = selected.name === "High" ? passengers : 0;

  if (!crowdChart) {
    crowdChart = new Chart(canvas, {
      type: "doughnut",
      data: {
        labels: ["Low", "Medium", "High"],
        datasets: [
          {
            data: [low, medium, high],
            backgroundColor: ["#4CAF50", "#FFC107", "#F44336"],
            borderWidth: 2,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: { position: "bottom" },
          title: {
            display: true,
            text: "Live Crowd Distribution",
          },
        },
      },
    });
  } else {
    crowdChart.data.datasets[0].data = [low, medium, high];
    crowdChart.update();
  }
}

/* =========================================================
   ETA
========================================================= */

function formatETA(minutes) {
  minutes = Number(minutes) || 0;

  if (minutes >= 60) {
    const hours = Math.floor(minutes / 60);
    const remaining = minutes % 60;

    if (remaining === 0) {
      return hours + " hour";
    }

    return hours + " hour " + remaining + " minutes";
  }

  return minutes + " minutes";
}

function haversineKm(pointA, pointB) {
  if (
    !pointA ||
    !pointB ||
    pointA.some((value) => !Number.isFinite(Number(value))) ||
    pointB.some((value) => !Number.isFinite(Number(value)))
  ) {
    return 0;
  }

  const toRad = (value) => (Number(value) * Math.PI) / 180;
  const lat1 = toRad(pointA[0]);
  const lat2 = toRad(pointB[0]);
  const deltaLat = toRad(Number(pointB[0]) - Number(pointA[0]));
  const deltaLng = toRad(Number(pointB[1]) - Number(pointA[1]));

  const a =
    Math.sin(deltaLat / 2) ** 2 +
    Math.cos(lat1) * Math.cos(lat2) * Math.sin(deltaLng / 2) ** 2;

  return 6371 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
}

function getCurrentBusPosition() {
  if (busMarker && typeof busMarker.getLatLng === "function") {
    const point = busMarker.getLatLng();
    return [point.lat, point.lng];
  }

  return routeCoordinates[movementIndex] || null;
}

function getRouteDistanceKm(startIndex, endIndex) {
  if (!Array.isArray(routeCoordinates) || routeCoordinates.length < 2) {
    return 0;
  }

  const start = Math.max(
    0,
    Math.min(Number(startIndex) || 0, routeCoordinates.length - 1),
  );

  const end = Math.max(
    start,
    Math.min(Number(endIndex) || 0, routeCoordinates.length - 1),
  );

  let distance = 0;

  for (let i = start + 1; i <= end; i++) {
    distance += haversineKm(routeCoordinates[i - 1], routeCoordinates[i]);
  }

  return distance;
}

function findRouteIndexForStop(stopIndex, minimumIndex = 0) {
  if (
    !trackingData ||
    !Array.isArray(trackingData.stops) ||
    !routeCoordinates.length
  ) {
    return -1;
  }

  const stop = trackingData.stops[stopIndex];
  if (!stop) return -1;

  const target = [Number(stop.latitude), Number(stop.longitude)];

  let nearest = -1;
  let nearestDistance = Infinity;

  const start = Math.max(
    0,
    Math.min(Number(minimumIndex) || 0, routeCoordinates.length - 1),
  );

  for (let i = start; i < routeCoordinates.length; i++) {
    const distance = haversineKm(routeCoordinates[i], target);

    if (distance < nearestDistance) {
      nearestDistance = distance;
      nearest = i;
    }
  }

  return nearest;
}

function estimateMinutes(distanceKm, remainingStops = 0) {
  const safeDistance = Math.max(0, Number(distanceKm) || 0);
  const runningMinutes = (safeDistance / 25) * 60;
  const dwellMinutes = Math.max(0, Number(remainingStops) || 0) * 1.2;

  return Math.max(1, Math.ceil(runningMinutes + dwellMinutes));
}
/* =========================================================
   PASSWORD VISIBILITY AND LOGIN LOCKOUT TIMER
========================================================= */

function setupPasswordVisibilityToggles() {
  document.querySelectorAll("[data-password-toggle]").forEach((button) => {
    if (button.dataset.toggleBound === "true") return;

    button.dataset.toggleBound = "true";

    button.addEventListener("click", () => {
      const input = document.getElementById(button.dataset.passwordToggle);

      if (!input) return;

      const showPassword = input.type === "password";

      input.type = showPassword ? "text" : "password";

      button.classList.toggle("is-visible", showPassword);
      button.setAttribute("aria-pressed", String(showPassword));

      button.setAttribute(
        "aria-label",
        showPassword ? "Hide password" : "Show password",
      );

      button.setAttribute(
        "title",
        showPassword ? "Hide password" : "Show password",
      );
    });
  });
}

function setupLoginLockoutTimer() {
  const timer = document.getElementById("loginLockoutTimer");
  if (!timer) return;

  const submitButton = document.querySelector(
    '#loginForm form[action$="/login"] button[type="submit"]',
  );

  let remaining = Math.max(0, Number(timer.dataset.remaining) || 0);

  if (submitButton) {
    submitButton.disabled = remaining > 0;
  }

  timer.textContent = String(remaining);

  const tick = () => {
    remaining = Math.max(0, remaining - 1);
    timer.textContent = String(remaining);

    if (remaining <= 0) {
      if (submitButton) submitButton.disabled = false;

      const message = timer.closest(".lockout-message");

      if (message) {
        message.textContent = "Login is available again. You can try again.";
      }

      return;
    }

    window.setTimeout(tick, 1000);
  };

  if (remaining > 0) {
    window.setTimeout(tick, 1000);
  }
}

document.addEventListener("DOMContentLoaded", function () {
  setupPasswordVisibilityToggles();
  setupLoginLockoutTimer();
});

/* =========================================================
   LOGIN / REGISTER SWITCH
========================================================= */

function showRegister() {
  const authContainer = document.querySelector(".auth-container");

  if (!authContainer) return;

  authContainer.classList.add("show-register");
}

function showLogin() {
  const authContainer = document.querySelector(".auth-container");

  if (!authContainer) return;

  authContainer.classList.remove("show-register");
}

/* =========================================================
   AVAILABLE BUSES — COMPACT CARDS, SEARCH AND VIEW ALL
========================================================= */

let cachedAvailableBuses = null;
let showAllAvailableBuses = false;

async function loadAvailableBuses() {
  const container = document.getElementById("availableBuses");
  if (!container) return;

  try {
    const response = await fetch("/api/buses", {
      headers: { Accept: "application/json" },
    });

    if (!response.ok) {
      throw new Error("Bus list request failed");
    }

    const buses = await response.json();

    cachedAvailableBuses = Array.isArray(buses) ? buses : [];

    renderAvailableBuses();

    const search = document.getElementById("availableBusSearch");

    if (search && search.dataset.bound !== "true") {
      search.dataset.bound = "true";

      search.addEventListener("input", function () {
        renderAvailableBuses();
      });
    }
  } catch (error) {
    console.error("Available buses error:", error);

    container.innerHTML =
      '<div class="loading-card">⚠️ Unable to load available buses.</div>';
  }
}

function toggleAvailableBuses() {
  showAllAvailableBuses = !showAllAvailableBuses;
  renderAvailableBuses();
}

function renderAvailableBuses() {
  const container = document.getElementById("availableBuses");

  if (!container || !Array.isArray(cachedAvailableBuses)) return;

  const search = document.getElementById("availableBusSearch");

  const query = search ? search.value.trim().toLocaleLowerCase() : "";

  const filtered = cachedAvailableBuses.filter((bus) =>
    String(bus.bus_number || "")
      .toLocaleLowerCase()
      .includes(query),
  );

  const shown =
    query || showAllAvailableBuses ? filtered : filtered.slice(0, 3);

  const count = document.getElementById("availableBusCount");

  if (count) {
    count.textContent = `(${filtered.length})`;
  }

  const viewAllButton = document.getElementById("viewAllBusesButton");

  if (viewAllButton) {
    viewAllButton.hidden = Boolean(query) || cachedAvailableBuses.length === 0;

    viewAllButton.textContent = showAllAvailableBuses
      ? "Show Less"
      : "View All";

    viewAllButton.setAttribute("aria-expanded", String(showAllAvailableBuses));
  }

  container.replaceChildren();

  if (!filtered.length) {
    const empty = document.createElement("div");

    empty.className = "loading-card";

    empty.textContent = query
      ? "No bus matches that number."
      : "No buses available at the moment.";

    container.appendChild(empty);
    return;
  }

  shown.forEach((bus) => {
    const card = document.createElement("article");
    card.className = "available-bus-card";

    const heading = document.createElement("h3");
    heading.textContent = `🚌 ${bus.bus_number || "Bus"}`;

    const locations = document.createElement("p");
    locations.className = "available-bus-route";

    locations.textContent = `📍 ${bus.start_location || "Unknown"} → 🏁 ${bus.destination || "Unknown"}`;

    const typeParagraph = document.createElement("p");
    typeParagraph.className = "available-bus-type";

    typeParagraph.textContent = `🚍 ${bus.bus_type === "Special" ? "Special Bus" : bus.bus_type || "Regular"}`;

    const statusText = String(bus.status || "Unknown");
    const isRunning = statusText.toLocaleLowerCase() === "running";

    const status = document.createElement("span");

    status.className = `bus-status ${isRunning ? "status-running" : "status-stopped"}`;

    status.textContent = `● ${statusText}`;

    const trackButton = document.createElement("button");

    trackButton.type = "button";
    trackButton.className = "primary-button";
    trackButton.dataset.trackBus = String(bus.id);
    trackButton.textContent = "Track Bus";

    trackButton.addEventListener("click", function () {
      window.location.href = "/tracking/" + this.dataset.trackBus;
    });

    card.append(heading, locations, typeParagraph, status, trackButton);

    container.appendChild(card);
  });
}

/* =========================================================
   ADMIN PAGE
========================================================= */

function openBusManagement() {
  window.location.href = "/admin/add_bus";
}

function closeBusManagement() {
  const section = document.getElementById("busManagement");

  if (section) {
    section.classList.remove("show");
  }
}

/* =========================================================
   ADD STOP INPUT
========================================================= */

function addStopInput() {
  const container = document.getElementById("stopInputs");

  if (!container) return;

  const stopRow = document.createElement("div");

  stopRow.className = "stop-form-row";

  const nameInput = document.createElement("input");

  nameInput.type = "text";
  nameInput.placeholder = "Enter Bus Stop Name";
  nameInput.className = "stop-name";
  nameInput.required = true;

  const searchButton = document.createElement("button");

  searchButton.type = "button";
  searchButton.className = "location-button";
  searchButton.textContent = "🔍 Search";

  searchButton.addEventListener("click", function () {
    searchStop(this);
  });

  const latitudeInput = document.createElement("input");

  latitudeInput.type = "number";
  latitudeInput.step = "any";
  latitudeInput.placeholder = "Latitude";
  latitudeInput.className = "stop-lat";
  latitudeInput.readOnly = true;
  latitudeInput.required = true;

  const longitudeInput = document.createElement("input");

  longitudeInput.type = "number";
  longitudeInput.step = "any";
  longitudeInput.placeholder = "Longitude";
  longitudeInput.className = "stop-lng";
  longitudeInput.readOnly = true;
  longitudeInput.required = true;

  const removeButton = document.createElement("button");

  removeButton.type = "button";
  removeButton.className = "stop-delete-button";
  removeButton.textContent = "🗑️ Delete";

  removeButton.addEventListener("click", function () {
    deleteStopRow(this);
  });

  const status = document.createElement("div");

  status.className = "location-status";
  status.textContent = "Enter stop name and search";

  stopRow.append(
    nameInput,
    searchButton,
    latitudeInput,
    longitudeInput,
    removeButton,
    status,
  );

  container.appendChild(stopRow);
}

/* =========================================================
   DELETE STOP ROW
========================================================= */

function deleteStopRow(button) {
  if (!button) return;

  const row = button.closest(".stop-form-row");
  if (!row) return;

  row.remove();

  const container = document.getElementById("stopInputs");

  if (container && container.children.length === 0) {
    addStopInput();
  }
}

/* =========================================================
   SEARCH STOP LOCATION
========================================================= */

async function searchStop(button) {
  const row = button.closest(".stop-form-row");
  if (!row) return;

  const nameInput = row.querySelector(".stop-name");
  const latInput = row.querySelector(".stop-lat");
  const lngInput = row.querySelector(".stop-lng");
  const status = row.querySelector(".location-status");

  if (!nameInput || !latInput || !lngInput || !status) {
    return;
  }

  const stopName = nameInput.value.trim();

  if (!stopName) {
    status.innerText = "❌ Enter stop name first";
    return;
  }

  button.disabled = true;
  button.innerText = "Searching...";
  status.innerText = "🔎 Finding location...";

  try {
    const response = await fetch(
      "https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" +
        encodeURIComponent(stopName + ", Andhra Pradesh, India"),
      {
        headers: {
          Accept: "application/json",
        },
      },
    );

    if (!response.ok) {
      throw new Error("Location service error");
    }

    const data = await response.json();

    if (!data || data.length === 0) {
      status.innerText = "❌ Location not found";

      latInput.value = "";
      lngInput.value = "";

      return;
    }

    latInput.value = data[0].lat;
    lngInput.value = data[0].lon;

    status.innerText = "✅ Location found";
  } catch (error) {
    console.error("Stop search error:", error);
    status.innerText = "❌ Search failed";
  } finally {
    button.disabled = false;
    button.innerText = "🔍 Search";
  }
}

/* =========================================================
   PREPARE STOPS
========================================================= */

function prepareStops() {
  const rows = document.querySelectorAll(".stop-form-row");

  const stops = [];
  let stopsDataInvalid = false;

  rows.forEach((row) => {
    if (stopsDataInvalid) return;

    const nameElement = row.querySelector(".stop-name");
    const latitudeElement = row.querySelector(".stop-lat");
    const longitudeElement = row.querySelector(".stop-lng");

    if (!nameElement || !latitudeElement || !longitudeElement) {
      return;
    }

    const name = nameElement.value.trim();
    const latitude = latitudeElement.value;
    const longitude = longitudeElement.value;

    if (!name && !latitude && !longitude) {
      return;
    }

    if (!name || !latitude || !longitude) {
      alert(
        "Complete each stop row with a name, latitude and longitude, or remove the empty row.",
      );

      nameElement.focus();
      stopsDataInvalid = true;

      return;
    }

    const latValue = Number(latitude);
    const lngValue = Number(longitude);

    if (
      !Number.isFinite(latValue) ||
      latValue < -90 ||
      latValue > 90 ||
      !Number.isFinite(lngValue) ||
      lngValue < -180 ||
      lngValue > 180
    ) {
      alert("Use latitude from -90 to 90 and longitude from -180 to 180.");

      latitudeElement.focus();
      stopsDataInvalid = true;

      return;
    }

    stops.push({
      name,
      latitude: latValue,
      longitude: lngValue,
    });
  });

  if (stopsDataInvalid) return false;

  const stopsData = document.getElementById("stopsData");

  if (stopsData) {
    stopsData.value = JSON.stringify(stops);
  }

  return true;
}

/* =========================================================
   ADMIN SIDEBAR ACTIVE PAGE
========================================================= */

function setActiveAdminSidebar() {
  const sidebar = document.querySelector(".admin-sidebar");

  if (!sidebar) return;

  const currentPath = window.location.pathname;

  const links = sidebar.querySelectorAll("a[href]");

  links.forEach((link) => {
    link.classList.remove("active");

    const linkPath = new URL(link.href, window.location.origin).pathname;

    if (
      linkPath === currentPath ||
      (currentPath.startsWith(linkPath) && linkPath !== "/admin")
    ) {
      link.classList.add("active");
    }
  });
}

/* =========================================================
   ADMIN STOP FORM EVENTS
========================================================= */

function setupStopFormEvents() {
  const stopInputs = document.getElementById("stopInputs");

  if (!stopInputs) return;

  const searchButtons = stopInputs.querySelectorAll(".search-stop-button");

  searchButtons.forEach((button) => {
    if (button.dataset.jsBound === "true") return;

    button.dataset.jsBound = "true";

    button.addEventListener("click", function () {
      searchStop(this);
    });
  });

  const deleteButtons = stopInputs.querySelectorAll(".delete-stop-row-button");

  deleteButtons.forEach((button) => {
    if (button.dataset.jsBound === "true") return;

    button.dataset.jsBound = "true";

    button.addEventListener("click", function () {
      deleteStopRow(this);
    });
  });
}

/* =========================================================
   ADMIN BUS FORM
========================================================= */

function setupBusForm() {
  const form = document.querySelector("#busManagement form");

  if (!form) return;
  if (form.dataset.jsBound === "true") return;

  form.dataset.jsBound = "true";

  form.addEventListener("submit", function (event) {
    if (!prepareStops()) {
      event.preventDefault();
    }
  });
}

/* =========================================================
   PAGE LOAD
========================================================= */

document.addEventListener("DOMContentLoaded", function () {
  if (document.getElementById("fromLocation")) {
    loadLocations();
    loadAvailableBuses();
  }

  if (document.getElementById("map")) {
    loadTrackingBus();
  }

  setActiveAdminSidebar();
  setupStopFormEvents();
  setupBusForm();

  const stopInputs = document.getElementById("stopInputs");

  if (stopInputs && stopInputs.children.length === 0) {
    addStopInput();
  }
});

/* =========================================================
   PROFILE POPUP
========================================================= */

document.addEventListener("DOMContentLoaded", function () {
  const profileArea = document.getElementById("profileArea");
  const profilePopup = document.getElementById("profilePopup");

  if (!profileArea || !profilePopup) return;

  profileArea.addEventListener("click", function (event) {
    event.stopPropagation();
    profilePopup.classList.toggle("show");
  });

  document.addEventListener("click", function () {
    profilePopup.classList.remove("show");
  });

  profilePopup.addEventListener("click", function (event) {
    event.stopPropagation();
  });
});

/* =========================================================
   USER PROFILE SECTIONS
========================================================= */

function hideProfileSections() {
  const sections = [
    "profileSection",
    "usernameSection",
    "passwordSection",
    "reportsSection",
  ];

  sections.forEach(function (id) {
    const section = document.getElementById(id);

    if (section) {
      section.classList.remove("show");
    }
  });
}

function showProfileSection(section) {
  hideProfileSections();

  const profilePopup = document.getElementById("profilePopup");

  if (profilePopup) {
    profilePopup.classList.remove("show");
  }

  let targetId = null;

  if (section === "profile") targetId = "profileSection";
  if (section === "username") targetId = "usernameSection";
  if (section === "password") targetId = "passwordSection";
  if (section === "reports") targetId = "reportsSection";

  if (!targetId) return;

  const target = document.getElementById(targetId);

  if (target) {
    target.classList.add("show");
  }
}

/* =========================================================
   ADMIN PROFILE PAGE
========================================================= */

function setupAdminProfilePage() {
  const profileForm = document.getElementById("adminProfileForm");

  if (!profileForm) return;

  profileForm.addEventListener("submit", function () {
    const usernameInput = document.getElementById("adminUsername");

    if (usernameInput && !usernameInput.value.trim()) {
      alert("Please enter Admin Username.");
      return;
    }
  });
}

/* =========================================================
   ADMIN USERNAME FORM
========================================================= */

function setupAdminUsernameForm() {
  const form = document.getElementById("adminUsernameForm");

  if (!form) return;

  form.addEventListener("submit", function (event) {
    const input = document.getElementById("newAdminUsername");

    if (!input) return;

    const username = input.value.trim();

    if (!username) {
      event.preventDefault();
      alert("Please enter Admin Username.");
    }
  });
}

/* =========================================================
   ADMIN PASSWORD FORM
========================================================= */

function setupAdminPasswordForm() {
  const form = document.getElementById("adminPasswordForm");

  if (!form) return;

  form.addEventListener("submit", function (event) {
    const password = document.getElementById("newAdminPassword");
    const confirmPassword = document.getElementById("confirmAdminPassword");

    if (!password || !confirmPassword) return;

    if (password.value !== confirmPassword.value) {
      event.preventDefault();
      alert("Passwords do not match.");
    }
  });
}

/* =========================================================
   ADMIN PROFILE PAGE EVENTS
========================================================= */

document.addEventListener("DOMContentLoaded", function () {
  setupAdminProfilePage();
  setupAdminUsernameForm();
  setupAdminPasswordForm();
});

/* =========================================================
   CONFIRM DELETE
========================================================= */

function confirmDelete(message) {
  if (!message) {
    message = "Are you sure you want to delete this item?";
  }

  return window.confirm(message);
}

/* =========================================================
   ADMIN DELETE BUTTONS
========================================================= */

document.addEventListener("DOMContentLoaded", function () {
  const deleteButtons = document.querySelectorAll(
    ".delete-button, .delete-btn, [data-confirm-delete]",
  );

  deleteButtons.forEach(function (button) {
    if (button.dataset.confirmBound === "true") return;

    button.dataset.confirmBound = "true";

    button.addEventListener("click", function (event) {
      const message =
        this.dataset.confirmDelete ||
        "Are you sure you want to delete this item?";

      if (!window.confirm(message)) {
        event.preventDefault();
      }
    });
  });
});

/* =========================================================
   STOP SIMULATION WHEN LEAVING TRACKING PAGE
========================================================= */

window.addEventListener("beforeunload", function () {
  stopBusSimulation();

  if (crowdTimer) {
    clearInterval(crowdTimer);
    crowdTimer = null;
  }
});
