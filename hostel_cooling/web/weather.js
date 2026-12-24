(() => {
  const status = $("city-status");
  const results = $("city-results");
  const choices = $("city-list");
  let request = 0;
  function reset(message = "") {
    request++;
    status.textContent = message;
    results.replaceChildren();
  }
  $("city-query").oninput = () => {
    reset();
    $("city-choice").hidden = true;
  };
  choices.onchange = () => reset();
  $("city-search").onsubmit = async (event) => {
    event.preventDefault();
    reset("Searching…");
    $("city-choice").hidden = true;
    const id = request;
    try {
      const { places } = await api("/api/places", { query: $("city-query").value.trim() });
      if (id !== request) return;
      choices.replaceChildren(...places.map(place =>
        new Option(place.label, JSON.stringify([place.latitude, place.longitude]))));
      $("city-choice").hidden = !places.length;
      status.textContent = places.length ? "" : "No matches. Try a nearby town.";
    } catch (error) {
      if (id === request) status.textContent = error.message;
    }
  };
  document.addEventListener("input", event => {
    if (!$("weather").contains(event.target)) reset();
  });
  document.addEventListener("click", event => {
    if (event.target.closest("[data-activity]")) reset();
  });
  $("city-plan").onclick = async () => {
    reset();
    if (!validNumbers([...numeric, ...roomNumbers])) return;
    const [latitude, longitude] = JSON.parse(choices.value);
    const id = request;
    const version = scenarioVersion;
    status.textContent = "Fetching weather and simulating 12 hours…";
    try {
      const { rows, timezone } = await api("/api/weather-plan", {
        latitude, longitude, conditions: { ...scenario(), rain: false }, room: room(), current, hours: 12,
      });
      if (id !== request) return;
      if (version !== scenarioVersion) return reset("Room changed. Run the plan again.");
      const first = rows[0];
      for (const field of ["outdoor_c", "outdoor_rh", "solar_w_m2", "wind_ms"])
        $(field).value = first[field];
      $("hour").value = Number(first.time.slice(11, 13));
      $("rain").checked = first.rain;
      invalidate();
      syncStats();
      status.textContent = timezone + " · Updated outdoor temperature, humidity, sun, wind, rain and time.";
      const table = el("table");
      table.append(el("caption", "Hourly settings and simulated indoor conditions at hour end"));
      const header = el("tr");
      for (const title of ["Local", "Outside", "Settings", "Indoor"]) header.append(el("th", title));
      table.append(header);
      for (const row of rows) {
        const tr = el("tr");
        const a = row.action;
        tr.append(el("th", row.time.slice(11, 16)),
          el("td", row.outdoor_c.toFixed(1) + "°C" + (row.rain ? " · Rain" : "")),
          el("td", "Fan " + a.fan + ", window " + a.window * 100 + "%, curtains " + (a.curtain ? "closed" : "open")),
          el("td", row.end_indoor_c.toFixed(1) + "°C · " + Math.round(row.end_rh) + "% RH"));
        table.append(tr);
      }
      results.append(table);
    } catch (error) {
      if (id === request) status.textContent = error.message;
    }
  };
})();
