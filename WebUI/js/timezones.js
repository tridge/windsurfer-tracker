// The timezones offered for an event (manage.html, home.html Event Settings), and a default
// home location for each.
const Timezones = (() => {
const groups = [
    ["Pacific / Oceania", [
        ["Pacific/Auckland", "New Zealand (GMT+12/+13 DST)"],
        ["Pacific/Chatham", "Chatham Islands (GMT+12:45/+13:45 DST)"],
        ["Pacific/Fiji", "Fiji (GMT+12/+13 DST)"],
        ["Pacific/Tongatapu", "Tonga (GMT+13)"],
        ["Pacific/Noumea", "New Caledonia (GMT+11)"],
        ["Pacific/Guadalcanal", "Solomon Islands (GMT+11)"],
        ["Pacific/Port_Moresby", "Papua New Guinea (GMT+10)"],
        ["Pacific/Guam", "Guam (GMT+10)"],
        ["Pacific/Tahiti", "Tahiti (GMT-10)"],
        ["Pacific/Honolulu", "Hawaii (GMT-10)"],
        ["Pacific/Marquesas", "Marquesas (GMT-9:30)"],
        ["Pacific/Gambier", "Gambier (GMT-9)"]]],
    ["Australia", [
        ["Australia/Sydney", "Sydney/Canberra (GMT+10/+11 DST)"],
        ["Australia/Melbourne", "Melbourne (GMT+10/+11 DST)"],
        ["Australia/Brisbane", "Brisbane (GMT+10)"],
        ["Australia/Hobart", "Hobart (GMT+10/+11 DST)"],
        ["Australia/Adelaide", "Adelaide (GMT+9:30/+10:30 DST)"],
        ["Australia/Darwin", "Darwin (GMT+9:30)"],
        ["Australia/Perth", "Perth (GMT+8)"],
        ["Australia/Lord_Howe", "Lord Howe Island (GMT+10:30/+11 DST)"],
        ["Australia/Eucla", "Eucla (GMT+8:45)"]]],
    ["Asia", [
        ["Asia/Tokyo", "Japan (GMT+9)"],
        ["Asia/Seoul", "South Korea (GMT+9)"],
        ["Asia/Shanghai", "China (GMT+8)"],
        ["Asia/Hong_Kong", "Hong Kong (GMT+8)"],
        ["Asia/Taipei", "Taiwan (GMT+8)"],
        ["Asia/Singapore", "Singapore (GMT+8)"],
        ["Asia/Manila", "Philippines (GMT+8)"],
        ["Asia/Kuala_Lumpur", "Malaysia (GMT+8)"],
        ["Asia/Jakarta", "Indonesia West (GMT+7)"],
        ["Asia/Bangkok", "Thailand (GMT+7)"],
        ["Asia/Ho_Chi_Minh", "Vietnam (GMT+7)"],
        ["Asia/Kolkata", "India (GMT+5:30)"],
        ["Asia/Dubai", "UAE/Gulf (GMT+4)"],
        ["Asia/Jerusalem", "Israel (GMT+2/+3 DST)"]]],
    ["Europe", [
        ["Europe/London", "UK (GMT+0/+1 DST)"],
        ["Europe/Dublin", "Ireland (GMT+0/+1 DST)"],
        ["Europe/Lisbon", "Portugal (GMT+0/+1 DST)"],
        ["Europe/Paris", "France (GMT+1/+2 DST)"],
        ["Europe/Berlin", "Germany (GMT+1/+2 DST)"],
        ["Europe/Amsterdam", "Netherlands (GMT+1/+2 DST)"],
        ["Europe/Rome", "Italy (GMT+1/+2 DST)"],
        ["Europe/Madrid", "Spain (GMT+1/+2 DST)"],
        ["Europe/Stockholm", "Sweden (GMT+1/+2 DST)"],
        ["Europe/Athens", "Greece (GMT+2/+3 DST)"],
        ["Europe/Helsinki", "Finland (GMT+2/+3 DST)"],
        ["Europe/Moscow", "Russia/Moscow (GMT+3)"]]],
    ["Africa", [
        ["Africa/Cairo", "Egypt (GMT+2)"],
        ["Africa/Johannesburg", "South Africa (GMT+2)"],
        ["Africa/Lagos", "Nigeria (GMT+1)"],
        ["Africa/Nairobi", "Kenya (GMT+3)"],
        ["Africa/Casablanca", "Morocco (GMT+0/+1 DST)"]]],
    ["Americas", [
        ["America/New_York", "US Eastern (GMT-5/-4 DST)"],
        ["America/Chicago", "US Central (GMT-6/-5 DST)"],
        ["America/Denver", "US Mountain (GMT-7/-6 DST)"],
        ["America/Phoenix", "Arizona (GMT-7)"],
        ["America/Los_Angeles", "US Pacific (GMT-8/-7 DST)"],
        ["America/Anchorage", "Alaska (GMT-9/-8 DST)"],
        ["America/Toronto", "Canada Eastern (GMT-5/-4 DST)"],
        ["America/Vancouver", "Canada Pacific (GMT-8/-7 DST)"],
        ["America/Mexico_City", "Mexico City (GMT-6/-5 DST)"],
        ["America/Sao_Paulo", "Brazil (GMT-3)"],
        ["America/Buenos_Aires", "Argentina (GMT-3)"],
        ["America/Santiago", "Chile (GMT-4/-3 DST)"],
        ["America/Lima", "Peru (GMT-5)"],
        ["America/Bogota", "Colombia (GMT-5)"],
        ["America/Caracas", "Venezuela (GMT-4)"]]],
    ["Other", [
        ["UTC", "UTC (GMT+0)"]]]
];

const locations = {
        // Pacific / Oceania
        'Pacific/Auckland': { name: 'Auckland, New Zealand', lat: -36.8485, lon: 174.7633 },
        'Pacific/Chatham': { name: 'Chatham Islands', lat: -43.9500, lon: -176.5500 },
        'Pacific/Fiji': { name: 'Suva, Fiji', lat: -18.1416, lon: 178.4419 },
        'Pacific/Tongatapu': { name: "Nuku'alofa, Tonga", lat: -21.2087, lon: -175.1982 },
        'Pacific/Noumea': { name: 'Noumea, New Caledonia', lat: -22.2758, lon: 166.4580 },
        'Pacific/Guadalcanal': { name: 'Honiara, Solomon Islands', lat: -9.4289, lon: 159.9498 },
        'Pacific/Port_Moresby': { name: 'Port Moresby, PNG', lat: -9.4438, lon: 147.1803 },
        'Pacific/Guam': { name: 'Hagatna, Guam', lat: 13.4443, lon: 144.7937 },
        'Pacific/Tahiti': { name: 'Papeete, Tahiti', lat: -17.5516, lon: -149.5585 },
        'Pacific/Honolulu': { name: 'Honolulu, Hawaii', lat: 21.3069, lon: -157.8583 },
        'Pacific/Marquesas': { name: 'Marquesas Islands', lat: -9.4500, lon: -139.4000 },
        'Pacific/Gambier': { name: 'Gambier Islands', lat: -23.1167, lon: -134.9667 },
        // Australia
        'Australia/Sydney': { name: 'Sydney, Australia', lat: -33.8688, lon: 151.2093 },
        'Australia/Melbourne': { name: 'Melbourne, Australia', lat: -37.8136, lon: 144.9631 },
        'Australia/Brisbane': { name: 'Brisbane, Australia', lat: -27.4698, lon: 153.0251 },
        'Australia/Hobart': { name: 'Hobart, Tasmania', lat: -42.8821, lon: 147.3272 },
        'Australia/Adelaide': { name: 'Adelaide, Australia', lat: -34.9285, lon: 138.6007 },
        'Australia/Darwin': { name: 'Darwin, Australia', lat: -12.4634, lon: 130.8456 },
        'Australia/Perth': { name: 'Perth, Australia', lat: -31.9505, lon: 115.8605 },
        'Australia/Lord_Howe': { name: 'Lord Howe Island', lat: -31.5553, lon: 159.0821 },
        'Australia/Eucla': { name: 'Eucla, Australia', lat: -31.6833, lon: 128.8833 },
        // Asia
        'Asia/Tokyo': { name: 'Tokyo, Japan', lat: 35.6762, lon: 139.6503 },
        'Asia/Seoul': { name: 'Seoul, South Korea', lat: 37.5665, lon: 126.9780 },
        'Asia/Shanghai': { name: 'Shanghai, China', lat: 31.2304, lon: 121.4737 },
        'Asia/Hong_Kong': { name: 'Hong Kong', lat: 22.3193, lon: 114.1694 },
        'Asia/Taipei': { name: 'Taipei, Taiwan', lat: 25.0330, lon: 121.5654 },
        'Asia/Singapore': { name: 'Singapore', lat: 1.3521, lon: 103.8198 },
        'Asia/Manila': { name: 'Manila, Philippines', lat: 14.5995, lon: 120.9842 },
        'Asia/Kuala_Lumpur': { name: 'Kuala Lumpur, Malaysia', lat: 3.1390, lon: 101.6869 },
        'Asia/Jakarta': { name: 'Jakarta, Indonesia', lat: -6.2088, lon: 106.8456 },
        'Asia/Bangkok': { name: 'Bangkok, Thailand', lat: 13.7563, lon: 100.5018 },
        'Asia/Ho_Chi_Minh': { name: 'Ho Chi Minh City, Vietnam', lat: 10.8231, lon: 106.6297 },
        'Asia/Kolkata': { name: 'Mumbai, India', lat: 19.0760, lon: 72.8777 },
        'Asia/Dubai': { name: 'Dubai, UAE', lat: 25.2048, lon: 55.2708 },
        'Asia/Jerusalem': { name: 'Tel Aviv, Israel', lat: 32.0853, lon: 34.7818 },
        // Europe
        'Europe/London': { name: 'London, UK', lat: 51.5074, lon: -0.1278 },
        'Europe/Dublin': { name: 'Dublin, Ireland', lat: 53.3498, lon: -6.2603 },
        'Europe/Lisbon': { name: 'Lisbon, Portugal', lat: 38.7223, lon: -9.1393 },
        'Europe/Paris': { name: 'Paris, France', lat: 48.8566, lon: 2.3522 },
        'Europe/Berlin': { name: 'Berlin, Germany', lat: 52.5200, lon: 13.4050 },
        'Europe/Amsterdam': { name: 'Amsterdam, Netherlands', lat: 52.3676, lon: 4.9041 },
        'Europe/Rome': { name: 'Rome, Italy', lat: 41.9028, lon: 12.4964 },
        'Europe/Madrid': { name: 'Madrid, Spain', lat: 40.4168, lon: -3.7038 },
        'Europe/Stockholm': { name: 'Stockholm, Sweden', lat: 59.3293, lon: 18.0686 },
        'Europe/Athens': { name: 'Athens, Greece', lat: 37.9838, lon: 23.7275 },
        'Europe/Helsinki': { name: 'Helsinki, Finland', lat: 60.1699, lon: 24.9384 },
        'Europe/Moscow': { name: 'Moscow, Russia', lat: 55.7558, lon: 37.6173 },
        // Africa
        'Africa/Cairo': { name: 'Cairo, Egypt', lat: 30.0444, lon: 31.2357 },
        'Africa/Johannesburg': { name: 'Cape Town, South Africa', lat: -33.9249, lon: 18.4241 },
        'Africa/Lagos': { name: 'Lagos, Nigeria', lat: 6.5244, lon: 3.3792 },
        'Africa/Nairobi': { name: 'Nairobi, Kenya', lat: -1.2921, lon: 36.8219 },
        'Africa/Casablanca': { name: 'Casablanca, Morocco', lat: 33.5731, lon: -7.5898 },
        // Americas
        'America/New_York': { name: 'New York, USA', lat: 40.7128, lon: -74.0060 },
        'America/Chicago': { name: 'Chicago, USA', lat: 41.8781, lon: -87.6298 },
        'America/Denver': { name: 'Denver, USA', lat: 39.7392, lon: -104.9903 },
        'America/Phoenix': { name: 'Phoenix, USA', lat: 33.4484, lon: -112.0740 },
        'America/Los_Angeles': { name: 'Los Angeles, USA', lat: 34.0522, lon: -118.2437 },
        'America/Anchorage': { name: 'Anchorage, Alaska', lat: 61.2181, lon: -149.9003 },
        'America/Toronto': { name: 'Toronto, Canada', lat: 43.6532, lon: -79.3832 },
        'America/Vancouver': { name: 'Vancouver, Canada', lat: 49.2827, lon: -123.1207 },
        'America/Mexico_City': { name: 'Mexico City, Mexico', lat: 19.4326, lon: -99.1332 },
        'America/Sao_Paulo': { name: 'Rio de Janeiro, Brazil', lat: -22.9068, lon: -43.1729 },
        'America/Buenos_Aires': { name: 'Buenos Aires, Argentina', lat: -34.6037, lon: -58.3816 },
        'America/Santiago': { name: 'Santiago, Chile', lat: -33.4489, lon: -70.6693 },
        'America/Lima': { name: 'Lima, Peru', lat: -12.0464, lon: -77.0428 },
        'America/Bogota': { name: 'Bogota, Colombia', lat: 4.7110, lon: -74.0721 },
        'America/Caracas': { name: 'Caracas, Venezuela', lat: 10.4806, lon: -66.9036 },
        // Other
        'UTC': { name: 'Greenwich, UK', lat: 51.4772, lon: 0.0005 }
    };

// fill a <select> with the timezones; value (if given) is selected, added if it isn't listed
function fill(select, value) {
    select.textContent = '';
    for (const [label, opts] of groups) {
        const g = document.createElement('optgroup');
        g.label = label;
        for (const [v, t] of opts) g.appendChild(new Option(t, v));
        select.appendChild(g);
    }
    if (value) setValue(select, value);
}

function setValue(select, value) {
    if (![...select.options].some(o => o.value === value)) select.appendChild(new Option(value, value));
    select.value = value;
}

return { groups, locations, fill, setValue };
})();
