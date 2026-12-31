const db = require("./db");

async function listUsers(req, res) {
  const users = await db.all();
  res.json(users);
}

module.exports = { listUsers };
