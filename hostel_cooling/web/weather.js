(() => {
  const status = $("city-status");
  const results = $("city-results");
  const choices = $("city-list");
  const people = $("people");
  let request = 0;
  function addPerson(target) {
    const row = el("fieldset");
    const number = people.childElementCount + 1;
    row.append(el("legend", "Person " + number));
    const field = (label, name, input) => {
      const wrap = el("label", label);
      input.name = name;
      input.setAttribute("aria-label", "Person " + number + ": " + label);
      wrap.append(input);
      row.append(wrap);
    };
    const temperature = el("input");
    Object.assign(temperature, { type: "number", min: 20, max: 34, step: 0.5, required: true, value: target });
    field("Prefers (°C)", "target_c", temperature);
    const hours = { sleep_from: ["Sleeps from", 23], sleep_to: ["Wakes at", 7], away_from: ["Away from", 9], away_to: ["Back at", 17] };
    for (const [name, [label, usual]] of Object.entries(hours)) {
      const select = el("select");
      for (let h = 0; h < 24; h++)
        select.append(new Option(String(h).padStart(2, "0") + ":00", h, h === usual, h === usual));
      field(label, name, select);
    }
    people.append(row);
    $("add-person").hidden = number >= 4;
  }
  addPerson(26);
  addPerson(29);
  $("add-person").onclick = () => { reset(); addPerson(28); };
  $("share-room").onchange = event => { reset(); $("roommates").hidden = !event.target.checked; };
  $("roommates").oninput = () => reset();
  function shared() {
    return {
      fairness: Number($("fairness").value),
      people: [...people.children].map(row => {
        const value = name => Number(row.querySelector(`[name=${name}]`).value);
        return { target_c: value("target_c"), sleep: [value("sleep_from"), value("sleep_to")], away: [value("away_from"), value("away_to")] };
      }),
    };
  }
  function feeling(person) {
    if (person.activity === "away") return "Away";
    const gap = person.too_warm_c;
    const text = Math.abs(gap) < 0.5 ? "Comfortable" : Math.abs(gap).toFixed(1) + "° too " + (gap > 0 ? "warm" : "cool");
    return text + (person.activity === "sleep" ? " (asleep)" : "");
  }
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
    const together = $("share-room").checked;
    const invalid = together && people.querySelector(":invalid");
    if (invalid) return invalid.reportValidity();
    const [latitude, longitude] = JSON.parse(choices.value);
    const id = request;
    const version = scenarioVersion;
    status.textContent = "Fetching weather and simulating 12 hours…";
    try {
      const { rows, timezone } = await api("/api/weather-plan", {
        latitude, longitude, conditions: { ...scenario(), rain: false }, room: room(), current, hours: 12, ...(together ? shared() : {}),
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
      for (const title of ["Local", "Outside", "Settings", "Indoor", ...first.people.map((_, i) => "Person " + (i + 1))]) header.append(el("th", title));
      table.append(header);
      for (const row of rows) {
        const tr = el("tr");
        const a = row.action;
        tr.append(el("th", row.time.slice(11, 16)),
          el("td", row.outdoor_c.toFixed(1) + "°C" + (row.rain ? " · Rain" : "")),
          el("td", "Fan " + a.fan + ", window " + a.window * 100 + "%, curtains " + (a.curtain ? "closed" : "open")),
          el("td", row.end_indoor_c.toFixed(1) + "°C · " + Math.round(row.end_rh) + "% RH"),
          ...row.people.map(person => el("td", feeling(person))));
        table.append(tr);
      }
      results.append(table);
    } catch (error) {
      if (id === request) status.textContent = error.message;
    }
  };
})();
