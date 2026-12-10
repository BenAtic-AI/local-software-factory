import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./App";
import "./styles.css";
import "./flow/flow.css";
import "./flow/review.css";
import "./flow/shell.css";
import "./flow/stage.css";

const root = document.getElementById("root");
if (!root) throw new Error("The application root is missing.");

createRoot(root).render(<StrictMode><BrowserRouter><App /></BrowserRouter></StrictMode>);
