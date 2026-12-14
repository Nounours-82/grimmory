package org.booklore.controller;

import com.sun.net.httpserver.HttpServer;
import org.booklore.config.security.service.AuthenticationService;
import org.booklore.model.dto.BookLoreUser;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class BooknodeModuleControllerTest {
    @Test
    void disabledModuleDoesNotForwardRequests() throws Exception {
        var auth = mock(AuthenticationService.class);
        var mvc = MockMvcBuilders.standaloneSetup(new BooknodeModuleController(auth, "", 6061)).build();
        mvc.perform(get("/api/v1/booknode-module/enabled"))
                .andExpect(status().isOk())
                .andExpect(content().json("{\"enabled\":false}"));
        mvc.perform(get("/api/v1/booknode-module/state").header("Authorization", "Bearer mock-token"))
                .andExpect(status().isServiceUnavailable());
    }

    @Test
    void forwardsOnlyKnownRoutesWithTheCurrentGrimmorySession() throws Exception {
        String secret = "local-test-secret-with-32-characters";
        String jobId = "0123456789abcdef0123456789abcdef";
        var headers = new AtomicReference<String>();
        var body = new AtomicReference<String>();
        var server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        server.createContext("/jobs/" + jobId + "/apply", exchange -> {
            headers.set(exchange.getRequestHeaders().getFirst("Authorization") + "/"
                    + exchange.getRequestHeaders().getFirst("X-Grimmory-User-Id") + "/"
                    + exchange.getRequestHeaders().getFirst("X-Booknode-Secret"));
            body.set(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8));
            byte[] data = "{\"state\":\"running\"}".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200, data.length);
            try (var output = exchange.getResponseBody()) {
                output.write(data);
            }
        });
        server.start();
        try {
            var auth = mock(AuthenticationService.class);
            when(auth.getAuthenticatedUser()).thenReturn(BookLoreUser.builder().id(9L).build());
            var mvc = MockMvcBuilders.standaloneSetup(new BooknodeModuleController(auth, secret, server.getAddress().getPort())).build();
            mvc.perform(post("/api/v1/booknode-module/jobs/" + jobId + "/apply")
                            .header("Authorization", "Bearer mock-token")
                            .contentType("application/json")
                            .content("{\"selection\":{\"5\":[\"description\"]}}"))
                    .andExpect(status().isOk())
                    .andExpect(content().json("{\"state\":\"running\"}"));
            assertEquals("Bearer mock-token/9/" + secret, headers.get());
            assertEquals("{\"selection\":{\"5\":[\"description\"]}}", body.get());
            mvc.perform(post("/api/v1/booknode-module/unexpected").content("{}"))
                    .andExpect(status().isNotFound());
        } finally {
            server.stop(0);
        }
    }
}
