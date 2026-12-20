(() => {
  const frequency = document.getElementById("frequency");
  const weekly = document.getElementById("weekly-options");
  const monthly = document.getElementById("monthly-options");
  const update = () => {
    weekly.hidden = frequency.value !== "weekly";
    monthly.hidden = frequency.value !== "monthly";
  };
  frequency.addEventListener("change", update);
  update();
})();
