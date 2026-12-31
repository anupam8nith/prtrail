const express = require("express");
const { listUsers } = require("./users");

const app = express();
app.get("/users", listUsers);

module.exports = app;
